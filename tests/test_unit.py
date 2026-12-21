"""Pure unit tests (no Postgres/Redis needed): state machine, webhook signatures, ETA maths, delay classifier."""
import time
from datetime import datetime, timedelta, timezone

from app.services import signature
from app.services.delay import classify
from app.services.geo import eta_seconds, haversine_km
from app.services.state_machine import ALL_STATUSES, TERMINAL, allowed_next, can_transition

SECRET = "whsec_aiopen_r2_test"
BODY = b'{"id":"evt_1","type":"payment.succeeded","data":{"order_id":"o1","amount":250.0}}'


# ---------------------------------------------------------------- state machine
def test_happy_path_is_legal():
    path = ["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED"]
    assert all(can_transition(a, b) for a, b in zip(path, path[1:]))


def test_skipping_and_going_backwards_is_illegal():
    assert not can_transition("PLACED", "READY")
    assert not can_transition("PLACED", "DELIVERED")
    assert not can_transition("READY", "ACCEPTED")
    assert not can_transition("DELIVERED", "PLACED")


def test_terminal_states_have_no_exit():
    for s in TERMINAL:
        assert allowed_next(s) == []
        assert not any(can_transition(s, t) for t in ALL_STATUSES)


def test_cancellation_rules():
    for s in ("PLACED", "ACCEPTED", "READY"):
        assert can_transition(s, "CANCELLED")
    assert not can_transition("PICKED_UP", "CANCELLED")


def test_no_self_transitions():
    assert not any(can_transition(s, s) for s in ALL_STATUSES)


# ---------------------------------------------------------------- webhook signature
def test_valid_signature_accepted():
    now = int(time.time())
    ok, why = signature.verify(SECRET, signature.sign_header(SECRET, now, BODY), BODY, now)
    assert ok and why == "ok"


def test_forged_signature_rejected():
    now = int(time.time())
    ok, why = signature.verify(SECRET, signature.sign_header("wrong-secret", now, BODY), BODY, now)
    assert not ok and why == "signature_mismatch"


def test_tampered_body_rejected():
    now = int(time.time())
    header = signature.sign_header(SECRET, now, BODY)
    ok, why = signature.verify(SECRET, header, BODY.replace(b"250.0", b"1.0"), now)
    assert not ok and why == "signature_mismatch"


def test_old_timestamp_is_a_replay():
    old = int(time.time()) - 3600
    ok, why = signature.verify(SECRET, signature.sign_header(SECRET, old, BODY), BODY, time.time())
    assert not ok and why == "timestamp_out_of_tolerance"


def test_timestamp_is_covered_by_the_signature():
    now = int(time.time())
    sig = signature.compute(SECRET, now - 4000, BODY)
    ok, why = signature.verify(SECRET, f"t={now},v1={sig}", BODY, now)  # attacker swaps in a fresh t
    assert not ok and why == "signature_mismatch"


def test_missing_or_malformed_header():
    assert signature.verify(SECRET, None, BODY, time.time()) == (False, "missing_signature")
    assert signature.verify(SECRET, "garbage", BODY, time.time()) == (False, "malformed_signature")
    assert signature.verify(SECRET, "t=abc,v1=ff", BODY, time.time()) == (False, "malformed_signature")


# ---------------------------------------------------------------- geo + ETA
def test_haversine_known_distance():
    # Lucknow -> Kanpur is roughly 74 km as the crow flies
    assert 70 < haversine_km(26.8467, 80.9462, 26.4499, 80.3319) < 80
    assert haversine_km(26.0, 80.0, 26.0, 80.0) == 0


def test_eta_shrinks_as_rider_approaches_customer():
    pickup, drop = (26.85, 80.94), (26.88, 80.98)
    far = eta_seconds("PICKED_UP", (26.85, 80.94), pickup, drop)
    near = eta_seconds("PICKED_UP", (26.879, 80.979), pickup, drop)
    assert near < far and near >= 0


def test_eta_before_pickup_includes_both_legs():
    pickup, drop = (26.85, 80.94), (26.88, 80.98)
    before = eta_seconds("READY", (26.84, 80.93), pickup, drop)
    after = eta_seconds("PICKED_UP", (26.85, 80.94), pickup, drop)
    assert before > after


def test_eta_terminal_states():
    assert eta_seconds("DELIVERED", None, (0, 0), (0, 0)) == 0
    assert eta_seconds("CANCELLED", None, (0, 0), (0, 0)) is None


# ---------------------------------------------------------------- delay classifier
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


def _facts(**kw):
    base = dict(status="PLACED", payment_status="PENDING", created_at=NOW - timedelta(seconds=20), accepted_at=None,
                ready_at=None, assigned_at=None, picked_up_at=None, delivered_at=None, cancelled_at=None, rider_id=None,
                offers_expired=0, offers_declined=0, rider_silent_s=None, transit_estimate_s=900)
    base.update(kw)
    return base


def test_fresh_order_is_on_track():
    v = classify(_facts(), NOW)
    assert v["reason"] == "on_track" and not v["is_late"]


def test_unpaid_order_flags_payment():
    assert classify(_facts(created_at=NOW - timedelta(minutes=10)), NOW)["reason"] == "payment_delay"


def test_slow_restaurant():
    f = _facts(status="ACCEPTED", payment_status="PAID", created_at=NOW - timedelta(minutes=30), accepted_at=NOW - timedelta(minutes=25))
    v = classify(f, NOW)
    assert v["reason"] == "restaurant_prep_delay" and v["is_late"] and v["evidence"]


def test_no_rider_available_vs_unresponsive():
    base = dict(status="READY", payment_status="PAID", created_at=NOW - timedelta(minutes=20),
                accepted_at=NOW - timedelta(minutes=19), ready_at=NOW - timedelta(minutes=6))
    assert classify(_facts(**base), NOW)["reason"] == "no_rider_available"
    assert classify(_facts(**base, offers_expired=3), NOW)["reason"] == "rider_unresponsive"


def test_rider_offline_during_transit():
    f = _facts(status="PICKED_UP", payment_status="PAID", created_at=NOW - timedelta(minutes=25), accepted_at=NOW - timedelta(minutes=24),
               ready_at=NOW - timedelta(minutes=18), assigned_at=NOW - timedelta(minutes=17), picked_up_at=NOW - timedelta(minutes=5),
               rider_id="r1", rider_silent_s=240)
    assert classify(f, NOW)["reason"] == "rider_offline"


def test_slow_trip_is_detour():
    f = _facts(status="PICKED_UP", payment_status="PAID", created_at=NOW - timedelta(minutes=50), accepted_at=NOW - timedelta(minutes=49),
               ready_at=NOW - timedelta(minutes=44), assigned_at=NOW - timedelta(minutes=43), picked_up_at=NOW - timedelta(minutes=40),
               rider_id="r1", rider_silent_s=5)
    assert classify(f, NOW)["reason"] == "rider_detour_or_slow"


def test_cancelled_is_not_late():
    v = classify(_facts(status="CANCELLED", cancelled_at=NOW, created_at=NOW - timedelta(hours=2)), NOW)
    assert v["reason"] == "cancelled" and not v["is_late"]
