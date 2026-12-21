import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from sqlalchemy import select

from app.db import SessionLocal
from app.errors import AppError
from app.models import Offer, Order
from app.schemas import LocationIn
from app.security import Principal, get_principal
from app.services import dispatch
from app.services.locations import record_ping

router = APIRouter(prefix="/riders", tags=["riders"])


def _own_rider(rider_id: str, p: Principal) -> None:
    if p.role == "admin":
        return
    if p.role != "rider" or p.id != rider_id:
        raise AppError(403, "forbidden", "Riders can only act on their own account")


@router.post("/{rider_id}/location", summary="Location ping (every ~5 s). Silent for 60 s => offline")
async def ping(rider_id: str, body: LocationIn, principal: Principal = Depends(get_principal)):
    _own_rider(rider_id, principal)
    ts = await record_ping(rider_id, body.lat, body.lng)
    return {"ok": True, "online": True, "ts": ts}


@router.get("/{rider_id}/offers", summary="Live (unexpired) offers for this rider")
async def list_offers(rider_id: str, principal: Principal = Depends(get_principal)):
    _own_rider(rider_id, principal)
    async with SessionLocal() as s:
        rows = (await s.execute(
            select(Offer, Order).join(Order, Order.id == Offer.order_id)
            .where(Offer.rider_id == rider_id, Offer.status == "OFFERED", Offer.expires_at > datetime.now(timezone.utc))
            .order_by(Offer.created_at)
        )).all()
    return {"offers": [
        {"offer_id": o.id, "order_id": o.order_id, "expires_at": o.expires_at.isoformat(),
         "pickup": {"lat": od.pickup_lat, "lng": od.pickup_lng}, "dropoff": {"lat": od.dropoff_lat, "lng": od.dropoff_lng}}
        for o, od in rows
    ]}


@router.post("/{rider_id}/offers/{offer_id}/accept", summary="Accept an offer within 30 s")
async def accept(rider_id: str, offer_id: str, principal: Principal = Depends(get_principal)):
    _own_rider(rider_id, principal)
    return await dispatch.accept_offer(rider_id, offer_id)


@router.post("/{rider_id}/offers/{offer_id}/decline", summary="Decline an offer (goes to the next rider)")
async def decline(rider_id: str, offer_id: str, principal: Principal = Depends(get_principal)):
    _own_rider(rider_id, principal)
    await dispatch.decline_offer(rider_id, offer_id)
    return {"offer_id": offer_id, "status": "DECLINED"}
