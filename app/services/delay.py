"""Rules-first delay classification for ops and for the AI support answer. Pure.

Input `facts` (all datetimes tz-aware):
  status, payment_status, created_at, accepted_at, ready_at, assigned_at, picked_up_at,
  delivered_at, cancelled_at, rider_id, offers_expired, offers_declined,
  rider_silent_s (seconds since last ping, or None), transit_estimate_s
"""
from datetime import datetime

TOTAL_SLA_S = 45 * 60
PAYMENT_SLA_S = 3 * 60
PREP_SLA_S = 15 * 60
DISPATCH_SLA_S = 2 * 60
PICKUP_SLA_S = 10 * 60
TRANSIT_SLACK = 1.5
TRANSIT_BUFFER_S = 5 * 60
RIDER_OFFLINE_S = 60

REASONS = (
    "on_track", "cancelled", "payment_delay", "restaurant_prep_delay", "no_rider_available",
    "rider_unresponsive", "rider_delay_to_pickup", "rider_detour_or_slow", "rider_offline",
)

HUMAN = {
    "on_track": "the order is progressing within normal time limits",
    "cancelled": "the order was cancelled",
    "payment_delay": "the payment has not been confirmed yet",
    "restaurant_prep_delay": "the restaurant is taking longer than usual to prepare the food",
    "no_rider_available": "we are still looking for a free rider nearby",
    "rider_unresponsive": "nearby riders did not respond to the delivery request in time",
    "rider_delay_to_pickup": "the rider is taking longer than usual to reach the restaurant",
    "rider_detour_or_slow": "the delivery trip is taking longer than the expected travel time",
    "rider_offline": "the rider's phone has not sent a location update recently",
}

# Which reasons belong to which current status (used to blame the stage the order is stuck in).
_STAGE_REASONS = {
    "PLACED": ["payment_delay"],
    "ACCEPTED": ["restaurant_prep_delay"],
    "READY": ["rider_offline", "rider_delay_to_pickup", "rider_unresponsive", "no_rider_available"],
    "PICKED_UP": ["rider_offline", "rider_detour_or_slow"],
}


def _secs(a: datetime | None, b: datetime | None) -> float | None:
    return (b - a).total_seconds() if a and b else None


def _min(s: float) -> int:
    return round(s / 60)


def classify(f: dict, now: datetime) -> dict:
    status = f["status"]
    end = f.get("delivered_at") or f.get("cancelled_at") or now
    elapsed = _secs(f["created_at"], end) or 0.0
    over: dict[str, float] = {}
    evidence: list[str] = []

    if status == "CANCELLED":
        return {"is_late": False, "reason": "cancelled", "stage": status, "overruns": {}, "evidence": [], "elapsed_s": int(elapsed)}

    # 1. payment
    if f.get("payment_status") != "PAID" and elapsed > PAYMENT_SLA_S:
        over["payment_delay"] = elapsed - PAYMENT_SLA_S
        evidence.append(f"Payment still not confirmed {_min(elapsed)} min after the order was placed")

    # 2. restaurant preparation (accepted -> ready, or accepted -> now while still preparing)
    if f.get("accepted_at"):
        prep = _secs(f["accepted_at"], f.get("ready_at") or (end if status == "ACCEPTED" else None))
        if prep is not None and prep > PREP_SLA_S:
            over["restaurant_prep_delay"] = prep - PREP_SLA_S
            evidence.append(f"Restaurant needed {_min(prep)} min to prepare the food (usual limit {_min(PREP_SLA_S)} min)")

    # 3. dispatch (ready -> rider accepted)
    if f.get("ready_at"):
        disp = _secs(f["ready_at"], f.get("assigned_at") or (end if status == "READY" and not f.get("rider_id") else None))
        if disp is not None and disp > DISPATCH_SLA_S:
            reason = "rider_unresponsive" if (f.get("offers_expired", 0) + f.get("offers_declined", 0)) > 0 else "no_rider_available"
            over[reason] = disp - DISPATCH_SLA_S
            evidence.append(
                f"It took {_min(disp)} min to find a rider "
                f"({f.get('offers_expired', 0)} offers expired, {f.get('offers_declined', 0)} declined)"
            )

    # 4. rider -> restaurant
    if f.get("assigned_at"):
        pick = _secs(f["assigned_at"], f.get("picked_up_at") or (end if status == "READY" else None))
        if pick is not None and pick > PICKUP_SLA_S:
            over["rider_delay_to_pickup"] = pick - PICKUP_SLA_S
            evidence.append(f"Rider took {_min(pick)} min after accepting to pick the order up")

    # 5. restaurant -> customer
    if f.get("picked_up_at"):
        transit = _secs(f["picked_up_at"], f.get("delivered_at") or end)
        budget = TRANSIT_SLACK * f.get("transit_estimate_s", 900) + TRANSIT_BUFFER_S
        if transit is not None and transit > budget:
            over["rider_detour_or_slow"] = transit - budget
            evidence.append(f"Trip took {_min(transit)} min against an expected {_min(budget)} min")

    # 6. rider silent while carrying/collecting an order
    silent = f.get("rider_silent_s")
    if f.get("rider_id") and status in ("READY", "PICKED_UP") and silent is not None and silent > RIDER_OFFLINE_S:
        over["rider_offline"] = silent - RIDER_OFFLINE_S
        evidence.append(f"No location update from the rider for {int(silent)} s")

    reason = "on_track"
    if over:
        current = [r for r in _STAGE_REASONS.get(status, []) if r in over]
        reason = current[0] if current else max(over, key=over.get)
    is_late = elapsed > TOTAL_SLA_S or reason != "on_track"
    return {
        "is_late": is_late, "reason": reason, "stage": status,
        "overruns": {k: int(v) for k, v in over.items()}, "evidence": evidence, "elapsed_s": int(elapsed),
    }
