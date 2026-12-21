"""Load simulator: N moving riders + M orders over a time window, then verifies dispatch invariants.

    python scripts/simulate.py --base http://localhost:8000 --riders 100 --orders 200 --duration 120
"""
import argparse
import asyncio
import json
import random
import statistics
import sys
import time
import uuid
from collections import defaultdict
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.services.signature import sign_header  # noqa: E402

NEAR = {"lat": 26.8467, "lng": 80.9462}


def auth(tok): return {"Authorization": f"Bearer {tok}"}


async def main(a):
    stats = defaultdict(int)
    accepted_by = defaultdict(set)            # order -> riders whose accept returned 200 (must stay size 1)
    active = defaultdict(int)                 # rider -> live accepted orders
    max_active = defaultdict(int)
    ready_at, assigned_at, delivered = {}, {}, set()
    async with httpx.AsyncClient(base_url=a.base, timeout=30, limits=httpx.Limits(max_connections=300)) as c:
        r = await c.post("/api/eval/actors", json={"riders": a.riders, "restaurants": a.restaurants, "customers": a.customers,
                                                  "near": NEAR, "rider_capacity": a.capacity})
        r.raise_for_status()
        act = r.json()
        stop = asyncio.Event()

        async def rider_loop(rd):
            lat, lng = rd["lat"], rd["lng"]
            last_ping, mine = 0.0, []
            while not stop.is_set():
                now = time.time()
                if now - last_ping >= 5:
                    lat += random.uniform(-0.0004, 0.0004); lng += random.uniform(-0.0004, 0.0004)
                    resp = await c.post(f"/api/riders/{rd['id']}/location", json={"lat": lat, "lng": lng}, headers=auth(rd["token"]))
                    stats["pings"] += 1; stats[f"ping_{resp.status_code}"] += 1
                    last_ping = now
                resp = await c.get(f"/api/riders/{rd['id']}/offers", headers=auth(rd["token"]))
                if resp.status_code == 200:
                    for off in resp.json()["offers"]:
                        acc = await c.post(f"/api/riders/{rd['id']}/offers/{off['offer_id']}/accept", headers=auth(rd["token"]))
                        if acc.status_code == 200 and not acc.json().get("idempotent"):
                            oid = off["order_id"]
                            accepted_by[oid].add(rd["id"]); assigned_at[oid] = time.time(); stats["accepted"] += 1
                            active[rd["id"]] += 1; max_active[rd["id"]] = max(max_active[rd["id"]], active[rd["id"]])
                            mine.append([oid, now + random.uniform(3, 7), now + random.uniform(12, 25), False])
                        elif acc.status_code == 409:
                            stats["accept_409_" + acc.json()["error"]["code"]] += 1
                for item in list(mine):          # item = [order_id, pickup_at, deliver_at, picked_up?]
                    oid, pick_t, drop_t, picked = item
                    t = time.time()
                    if not picked and t >= pick_t:
                        s1 = await c.post(f"/api/orders/{oid}/status", json={"status": "PICKED_UP"}, headers=auth(rd["token"]))
                        if s1.status_code == 200:
                            item[3] = True
                        else:
                            stats["pickup_fail"] += 1
                    elif picked and t >= drop_t:
                        s2 = await c.post(f"/api/orders/{oid}/status", json={"status": "DELIVERED"}, headers=auth(rd["token"]))
                        if s2.status_code == 200:
                            delivered.add(oid); active[rd["id"]] -= 1; mine.remove(item)
                        else:
                            stats["deliver_fail"] += 1
                await asyncio.sleep(1)

        async def order_flow(i):
            await asyncio.sleep(i * a.duration / a.orders)
            cust = act["customers"][i % len(act["customers"])]
            rest = act["restaurants"][i % len(act["restaurants"])]
            r1 = await c.post("/api/orders", headers={**auth(cust["token"]), "Idempotency-Key": uuid.uuid4().hex},
                              json={"restaurant_id": rest["id"], "items": [{"name": "Meal", "price": 150, "qty": 1}],
                                    "delivery": {"lat": cust["lat"], "lng": cust["lng"]}})
            if r1.status_code != 201:
                stats[f"create_{r1.status_code}"] += 1; return
            o = r1.json(); stats["created"] += 1
            body = json.dumps({"id": "evt_" + uuid.uuid4().hex, "type": "payment.succeeded",
                               "data": {"order_id": o["id"], "amount": o["total"]}}).encode()
            await c.post("/api/payments/webhook", content=body, headers={"X-Signature": sign_header("whsec_aiopen_r2_test", int(time.time()), body)})
            await asyncio.sleep(random.uniform(2, 6))                      # kitchen time
            rr = await c.post(f"/api/orders/{o['id']}/status", json={"status": "READY"}, headers=auth(rest["token"]))
            if rr.status_code == 200:
                ready_at[o["id"]] = time.time(); stats["ready"] += 1

        riders = [asyncio.create_task(rider_loop(rd)) for rd in act["riders"]]
        await asyncio.gather(*[order_flow(i) for i in range(a.orders)])
        deadline = time.time() + a.drain
        while time.time() < deadline and len(delivered) < stats["ready"]:
            await asyncio.sleep(2)
        stop.set()
        await asyncio.gather(*riders, return_exceptions=True)

    lat = [assigned_at[o] - ready_at[o] for o in assigned_at if o in ready_at]
    double = {o: sorted(rs) for o, rs in accepted_by.items() if len(rs) > 1}
    over_cap = {r: n for r, n in max_active.items() if n > a.capacity}
    print("\n=== simulation report ===")
    for key in sorted(stats):
        print(f"  {key:32s} {stats[key]}")
    print(f"  orders delivered                 {len(delivered)}/{stats['ready']}")
    if lat:
        lat.sort()
        print(f"  ready->accepted latency          median {statistics.median(lat):.1f}s  p95 {lat[int(len(lat) * .95) - 1]:.1f}s")
    print(f"  double assignments               {len(double)}  {double or ''}")
    print(f"  riders over capacity             {len(over_cap)}  {over_cap or ''}")
    ok = not double and not over_cap
    print("RESULT:", "PASS (zero double assignment, capacity respected)" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--base", default="http://localhost:8000")
    p.add_argument("--riders", type=int, default=100)
    p.add_argument("--orders", type=int, default=200)
    p.add_argument("--restaurants", type=int, default=20)
    p.add_argument("--customers", type=int, default=50)
    p.add_argument("--capacity", type=int, default=2)
    p.add_argument("--duration", type=int, default=120, help="seconds over which orders are placed")
    p.add_argument("--drain", type=int, default=150, help="extra seconds to let deliveries finish")
    asyncio.run(main(p.parse_args()))
