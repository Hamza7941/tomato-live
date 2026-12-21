import os
import random
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx

from app.services.signature import sign_header

BASE = os.getenv("TEST_BASE_URL", "http://localhost:8000")
SECRET = os.getenv("WEBHOOK_SECRET", "whsec_aiopen_r2_test")


def new_area() -> dict:
    """A random spot in India. Every test uses its own area, so riders and orders left over
    from other tests (or earlier runs) are hundreds of km away and can never interfere."""
    return {"lat": round(random.uniform(9.0, 30.0), 4), "lng": round(random.uniform(72.0, 88.0), 4)}


def client() -> httpx.Client:
    return httpx.Client(base_url=BASE, timeout=20)


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def actors(c, near, riders=0, restaurants=1, customers=1, capacity=2):
    r = c.post("/api/eval/actors", json={"riders": riders, "restaurants": restaurants, "customers": customers,
                                         "near": near, "rider_capacity": capacity})
    assert r.status_code == 200, r.text
    return r.json()


def ping(c, rider, lat, lng):
    r = c.post(f"/api/riders/{rider['id']}/location", json={"lat": lat, "lng": lng}, headers=auth(rider["token"]))
    assert r.status_code == 200, r.text


def place_order(c, customer, restaurant, key=None, price=100):
    r = c.post("/api/orders", headers={**auth(customer["token"]), "Idempotency-Key": key or uuid.uuid4().hex},
               json={"restaurant_id": restaurant["id"], "items": [{"name": "Thali", "price": price, "qty": 1}],
                     "delivery": {"lat": customer["lat"], "lng": customer["lng"]}})
    assert r.status_code == 201, r.text
    return r.json()


def pay(c, order, event_id=None, t=None, secret=SECRET):
    body = ('{"id":"%s","type":"payment.succeeded","data":{"order_id":"%s","amount":%s}}'
            % (event_id or "evt_" + uuid.uuid4().hex, order["id"], order["total"])).encode()
    header = sign_header(secret, t or int(time.time()), body)
    return c.post("/api/payments/webhook", content=body, headers={"X-Signature": header, "Content-Type": "application/json"})


def set_status(c, token, order_id, status):
    return c.post(f"/api/orders/{order_id}/status", json={"status": status}, headers=auth(token))


def ready_order(c, customer, restaurant):
    o = place_order(c, customer, restaurant)
    assert pay(c, o).status_code == 200
    r = set_status(c, restaurant["token"], o["id"], "READY")
    assert r.status_code == 200, r.text
    return o


def offers(c, rider):
    return c.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider["token"])).json()["offers"]


def wait_for(fn, timeout=15, every=0.5):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(every)
    return fn()


def parallel(fn, items, workers=16):
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(fn, items))
