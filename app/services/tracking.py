from datetime import datetime, timedelta, timezone

from app.models import Order
from app.services.geo import eta_seconds
from app.services.locations import rider_status


async def build_snapshot(o: Order) -> dict:
    """Current rider position + ETA for an order (used by GET /orders/:id and the first SSE event)."""
    rider = None
    pos = None
    if o.rider_id:
        st = await rider_status(o.rider_id)
        rider = {"id": o.rider_id, "lat": st["lat"], "lng": st["lng"], "ts": st["ts"], "online": st["online"]}
        if st["lat"] is not None:
            pos = (st["lat"], st["lng"])
    eta = eta_seconds(o.status, pos, (o.pickup_lat, o.pickup_lng), (o.dropoff_lat, o.dropoff_lng))
    return {
        "order_id": o.id, "status": o.status, "payment_status": o.payment_status, "rider": rider,
        "eta_seconds": eta,
        "eta_at": (datetime.now(timezone.utc) + timedelta(seconds=eta)).isoformat() if eta is not None else None,
    }
