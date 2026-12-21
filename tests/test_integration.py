"""Integration tests against a running stack:  docker compose up -d  &&  pytest tests/test_integration.py
(needs ENABLE_EVAL=1). Set TEST_OFFER_TTL (seconds) to the API's OFFER_TTL_SECONDS to enable the expiry test.
Each test works in its own random area, so tests (and earlier runs) cannot interfere with each other."""
import os
import time
import uuid

import httpx
import pytest

from app.services.geo import haversine_km
from tests.helpers import (actors, auth, client, new_area, offers, parallel, pay, ping, place_order, ready_order,
                           set_status, wait_for)


@pytest.fixture(scope="module")
def c():
    with client() as cl:
        try:
            cl.get("/health")
        except httpx.HTTPError:
            pytest.skip("API not reachable; start it with docker compose up")
        yield cl


# ------------------------------------------------------------------ API / auth / errors
def test_error_format_and_auth(c):
    r = c.post("/api/orders", json={})
    assert r.status_code == 401 and set(r.json()["error"]) >= {"code", "message"}
    a = actors(c, new_area())
    r = c.post("/api/orders", json={"items": []}, headers=auth(a["customers"][0]["token"]))
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
    r = c.post("/api/orders", json={"restaurant_id": "x", "items": [{"name": "a", "price": 1}]},
               headers=auth(a["restaurants"][0]["token"]))
    assert r.status_code == 403  # restaurants cannot place orders


def test_idempotent_order_creation(c):
    a = actors(c, new_area())
    cust, rest = a["customers"][0], a["restaurants"][0]
    ids = parallel(lambda _: place_order(c, cust, rest, key="same-key")["id"], range(10))
    assert len(set(ids)) == 1
    r = c.post("/api/orders", headers={**auth(cust["token"]), "Idempotency-Key": "same-key"},
               json={"restaurant_id": rest["id"], "items": [{"name": "Other", "price": 5, "qty": 1}]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "idempotency_key_reuse"


# ------------------------------------------------------------------ state machine
def test_illegal_transitions_rejected(c):
    a = actors(c, new_area())
    cust, rest = a["customers"][0], a["restaurants"][0]
    o = place_order(c, cust, rest)
    assert set_status(c, rest["token"], o["id"], "READY").status_code == 409        # skip ACCEPTED
    assert set_status(c, rest["token"], o["id"], "ACCEPTED").status_code == 409     # unpaid
    assert pay(c, o).status_code == 200
    assert c.get(f"/api/orders/{o['id']}", headers=auth(cust["token"])).json()["status"] == "ACCEPTED"
    assert set_status(c, rest["token"], o["id"], "PICKED_UP").status_code == 409    # no rider yet
    assert set_status(c, cust["token"], o["id"], "CANCELLED").status_code == 200
    assert set_status(c, rest["token"], o["id"], "READY").status_code == 409        # terminal


# ------------------------------------------------------------------ payments
def test_forged_and_replayed_webhooks(c):
    a = actors(c, new_area())
    o = place_order(c, a["customers"][0], a["restaurants"][0])
    assert pay(c, o, secret="not-the-secret").status_code == 401                      # forged
    assert pay(c, o, t=int(time.time()) - 3600).status_code == 401                    # stale timestamp (replay)
    assert c.post("/api/payments/webhook", content=b"{}").status_code == 401          # unsigned
    first = pay(c, o, event_id="evt_fixed_" + o["id"])
    again = pay(c, o, event_id="evt_fixed_" + o["id"])
    assert first.json()["status"] == "processed" and again.json()["status"] == "duplicate"
    assert pay(c, {**o, "total": 1}).status_code == 422                               # wrong amount


# ------------------------------------------------------------------ dispatch races
def test_nearest_rider_is_offered_first(c):
    area = new_area()
    a = actors(c, area, riders=3)
    rest = a["restaurants"][0]
    # three riders at different distances from the restaurant, all within the 5 km search radius
    spots = [(rest["lat"] + 0.004, rest["lng"]), (rest["lat"] + 0.015, rest["lng"]), (rest["lat"] + 0.030, rest["lng"])]
    for rider, (lat, lng) in zip(a["riders"], spots):
        ping(c, rider, lat, lng)
    nearest = a["riders"][0]
    ready_order(c, a["customers"][0], rest)
    got = wait_for(lambda: [r for r in a["riders"] if offers(c, r)], timeout=10)
    assert [r["id"] for r in got] == [nearest["id"]], "the nearest rider must get the offer, and only that rider"


def test_no_double_offer_and_capacity_under_parallel_dispatch(c):
    area = new_area()
    a = actors(c, area, riders=10, restaurants=2, customers=4, capacity=2)
    for r in a["riders"]:
        ping(c, r, area["lat"], area["lng"])
    parallel(lambda i: ready_order(c, a["customers"][i % 4], a["restaurants"][i % 2]), range(14))
    time.sleep(5)
    per_order = {}
    for r in a["riders"]:
        offs = offers(c, r)
        assert len(offs) <= 2, "rider holds more live offers than capacity"
        for o in offs:
            per_order.setdefault(o["order_id"], []).append(r["id"])
    assert per_order, "no offers were created"
    assert all(len(v) == 1 for v in per_order.values()), "an order was offered to two riders at once"


def test_capacity_blocks_accept_and_frees_on_delivery(c):
    area = new_area()
    a = actors(c, area, riders=1, restaurants=1, customers=1, capacity=2)
    rider, rest, cust = a["riders"][0], a["restaurants"][0], a["customers"][0]
    ping(c, rider, area["lat"], area["lng"])
    for _ in range(4):
        ready_order(c, cust, rest)

    accepted = []
    end = time.time() + 40
    while len(accepted) < 2 and time.time() < end:      # accept whatever is offered, polling fast
        for off in offers(c, rider):
            r = c.post(f"/api/riders/{rider['id']}/offers/{off['offer_id']}/accept", headers=auth(rider["token"]))
            if r.status_code == 200 and off["order_id"] not in accepted:
                accepted.append(off["order_id"])
        time.sleep(0.5)
    assert len(accepted) == 2, f"expected the rider to accept 2 orders, got {len(accepted)}"

    time.sleep(8)  # the other two orders keep retrying, but the rider is full
    ping(c, rider, area["lat"], area["lng"])
    assert offers(c, rider) == [], "a full rider must not receive further offers"

    first = accepted[0]
    assert set_status(c, rider["token"], first, "PICKED_UP").status_code == 200
    assert set_status(c, rider["token"], first, "DELIVERED").status_code == 200
    ping(c, rider, area["lat"], area["lng"])
    assert wait_for(lambda: offers(c, rider), timeout=20), "capacity freed by delivery should unlock the next offer"


def test_parallel_accept_of_one_offer_assigns_once(c):
    area = new_area()
    a = actors(c, area, riders=1, restaurants=1, customers=1)
    rider, rest, cust = a["riders"][0], a["restaurants"][0], a["customers"][0]
    ping(c, rider, area["lat"], area["lng"])
    o = ready_order(c, cust, rest)
    off = wait_for(lambda: offers(c, rider), timeout=10)[0]
    res = parallel(lambda _: c.post(f"/api/riders/{rider['id']}/offers/{off['offer_id']}/accept",
                                    headers=auth(rider["token"])).status_code, range(12))
    assert 200 in res and set(res) <= {200, 409}
    assert c.get(f"/api/orders/{o['id']}", headers=auth(cust["token"])).json()["rider_id"] == rider["id"]


@pytest.mark.skipif(int(os.getenv("TEST_OFFER_TTL", "30")) > 10, reason="set TEST_OFFER_TTL (<=10) matching the API's OFFER_TTL_SECONDS")
def test_unaccepted_offer_moves_to_next_rider(c):
    ttl = int(os.getenv("TEST_OFFER_TTL"))
    area = new_area()
    a = actors(c, area, riders=2)
    for r in a["riders"]:
        ping(c, r, area["lat"], area["lng"])
    ready_order(c, a["customers"][0], a["restaurants"][0])
    first = wait_for(lambda: [r for r in a["riders"] if offers(c, r)], timeout=10)
    assert len(first) == 1
    time.sleep(ttl + 1)
    for r in a["riders"]:
        ping(c, r, area["lat"], area["lng"])
    second = wait_for(lambda: [r for r in a["riders"] if offers(c, r)], timeout=15)
    assert len(second) == 1 and second[0]["id"] != first[0]["id"]


# ------------------------------------------------------------------ tracking + AI support
def test_sse_snapshot_and_support_is_grounded(c):
    a = actors(c, new_area(), riders=1)
    cust, rest = a["customers"][0], a["restaurants"][0]
    o = place_order(c, cust, rest)
    with c.stream("GET", f"/api/orders/{o['id']}/track", headers=auth(cust["token"])) as s:
        assert s.status_code == 200 and "text/event-stream" in s.headers["content-type"]
        first = next(line for line in s.iter_lines() if line.startswith("event:"))
        assert first == "event: snapshot"
    ans = c.post("/api/support/ask", json={"question": "Where is my order?", "order_id": o["id"]}, headers=auth(cust["token"])).json()
    assert "PLACED" in ans["answer"] and ans["tools_called"]
    ghost = c.post("/api/support/ask", json={"question": "where is my order?", "order_id": str(uuid.uuid4())}, headers=auth(cust["token"])).json()
    assert ghost["status"] is None
