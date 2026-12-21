import hashlib
import json
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app import keys as k
from app.db import SessionLocal
from app.errors import AppError
from app.models import IdempotencyKey, Order, OrderEvent, User, new_id, utcnow
from app.rds import rds
from app.schemas import OrderCreate
from app.security import Principal
from app.services import dispatch, events
from app.services.state_machine import (
    ACCEPTED, CANCELLED, CUSTOMER_CANCEL_FROM, DELIVERED, PICKED_UP, READY, ROLE_TARGETS, TERMINAL,
    allowed_next, can_transition,
)

_TS_COL = {ACCEPTED: "accepted_at", READY: "ready_at", PICKED_UP: "picked_up_at", DELIVERED: "delivered_at", CANCELLED: "cancelled_at"}
_CENT = Decimal("0.01")


def _iso(dt):
    return dt.isoformat() if dt else None


def order_json(o: Order) -> dict:
    return {
        "id": o.id, "status": o.status, "total": float(o.total), "payment_status": o.payment_status,
        "customer_id": o.customer_id, "restaurant_id": o.restaurant_id, "rider_id": o.rider_id,
        "items": o.items, "notes": o.notes,
        "delivery": {"lat": o.dropoff_lat, "lng": o.dropoff_lng}, "pickup": {"lat": o.pickup_lat, "lng": o.pickup_lng},
        "created_at": _iso(o.created_at), "updated_at": _iso(o.updated_at), "accepted_at": _iso(o.accepted_at),
        "ready_at": _iso(o.ready_at), "picked_up_at": _iso(o.picked_up_at), "delivered_at": _iso(o.delivered_at),
        "cancelled_at": _iso(o.cancelled_at),
    }


def can_view(o: Order, p: Principal) -> bool:
    return p.role == "admin" or p.id in (o.customer_id, o.restaurant_id, o.rider_id)


async def load_order_for(order_id: str, principal: Principal) -> Order:
    async with SessionLocal() as s:
        o = await s.get(Order, order_id)
    if o is None:
        raise AppError(404, "order_not_found", "Order not found")
    if not can_view(o, principal):
        raise AppError(403, "forbidden", "You do not have access to this order")
    return o


async def set_order_meta(o: Order) -> None:
    pipe = rds.pipeline(transaction=False)
    pipe.hset(k.order_meta(o.id), mapping={
        "status": o.status, "plat": o.pickup_lat, "plng": o.pickup_lng, "dlat": o.dropoff_lat, "dlng": o.dropoff_lng,
        "rider": o.rider_id or "", "customer": o.customer_id,
    })
    pipe.expire(k.order_meta(o.id), 86400)
    await pipe.execute()


# ------------------------------------------------------------------ create (idempotent)
async def create_order(customer_id: str, data: OrderCreate, idem_key: str | None) -> tuple[Order, bool]:
    async with SessionLocal() as s:
        restaurant = await s.get(User, data.restaurant_id)
        customer = await s.get(User, customer_id)
    if restaurant is None or restaurant.role != "restaurant":
        raise AppError(404, "restaurant_not_found", "Restaurant not found")
    if restaurant.lat is None or restaurant.lng is None:
        raise AppError(422, "restaurant_location_missing", "Restaurant has no location configured")
    if data.delivery is not None:
        d_lat, d_lng = data.delivery.lat, data.delivery.lng
    elif customer is not None and customer.lat is not None:
        d_lat, d_lng = customer.lat, customer.lng
    else:
        raise AppError(422, "delivery_location_required", "Provide delivery {lat, lng}")

    if data.items:
        total = sum((i.price * i.qty for i in data.items), Decimal(0))
    else:
        total = data.total
    total = Decimal(total).quantize(_CENT, rounding=ROUND_HALF_UP)
    if total <= 0:
        raise AppError(422, "invalid_total", "Order total must be greater than zero")

    req_hash = hashlib.sha256(json.dumps({
        "r": data.restaurant_id, "d": [d_lat, d_lng], "t": str(total),
        "i": [[i.name, str(i.price), i.qty] for i in data.items],
    }, sort_keys=True).encode()).hexdigest()

    order = Order(
        id=new_id(), customer_id=customer_id, restaurant_id=restaurant.id, status="PLACED", payment_status="PENDING",
        total=total, items=[{"name": i.name, "price": float(i.price), "qty": i.qty} for i in data.items], notes=data.notes,
        pickup_lat=restaurant.lat, pickup_lng=restaurant.lng, dropoff_lat=d_lat, dropoff_lng=d_lng,
    )
    async with SessionLocal() as s:
        s.add(order)
        s.add(OrderEvent(order_id=order.id, type="order_created", data={"total": str(total)}))
        await s.flush()
        if idem_key:
            res = await s.execute(
                pg_insert(IdempotencyKey).values(customer_id=customer_id, key=idem_key, request_hash=req_hash, order_id=order.id)
                .on_conflict_do_nothing()
            )
            if res.rowcount == 0:  # key already used (a concurrent twin blocks on the unique index until it commits)
                await s.rollback()
                existing = (await s.execute(
                    select(IdempotencyKey).where(IdempotencyKey.customer_id == customer_id, IdempotencyKey.key == idem_key)
                )).scalar_one()
                if existing.request_hash != req_hash:
                    raise AppError(422, "idempotency_key_reuse", "Idempotency-Key was already used with a different request body")
                return await s.get(Order, existing.order_id), True
        await s.commit()
    await set_order_meta(order)
    return order, False


# ------------------------------------------------------------------ transitions
def _authorize(o: Order, new_status: str, p: Principal) -> None:
    if p.role == "admin":
        return
    if new_status not in ROLE_TARGETS.get(p.role, frozenset()):
        raise AppError(403, "forbidden", f"Role '{p.role}' cannot set status {new_status}")
    if p.role == "restaurant" and o.restaurant_id != p.id:
        raise AppError(403, "forbidden", "This order belongs to another restaurant")
    if p.role == "customer":
        if o.customer_id != p.id:
            raise AppError(403, "forbidden", "This is not your order")
        if o.status not in CUSTOMER_CANCEL_FROM:
            raise AppError(409, "cancellation_not_allowed", f"An order in {o.status} can no longer be cancelled by the customer",
                           {"from": o.status, "to": new_status})
    if p.role == "rider" and o.rider_id != p.id:
        raise AppError(403, "forbidden", "You are not the rider assigned to this order")


async def transition_order(order_id: str, new_status: str, principal: Principal) -> Order:
    async with SessionLocal() as s:
        order = await s.get(Order, order_id)
        if order is None:
            raise AppError(404, "order_not_found", "Order not found")
        _authorize(order, new_status, principal)
        cur = order.status
        if new_status == ACCEPTED and cur == ACCEPTED and order.payment_status == "PAID":
            return order  # payment already accepted the order; the restaurant's confirmation is a harmless no-op
        if not can_transition(cur, new_status):
            raise AppError(409, "illegal_transition", f"Cannot move order from {cur} to {new_status}",
                           {"from": cur, "to": new_status, "allowed": allowed_next(cur)})
        if new_status == ACCEPTED and order.payment_status != "PAID":
            raise AppError(409, "payment_required", "An order is accepted only after its payment succeeds")
        if new_status == PICKED_UP and not order.rider_id:
            raise AppError(409, "no_rider_assigned", "Cannot pick up an order that has no assigned rider")

        now = utcnow()
        values = {"status": new_status, "updated_at": now, _TS_COL[new_status]: now}
        if new_status == CANCELLED and order.payment_status == "PAID":
            values["payment_status"] = "REFUNDED"  # mock provider: refund is immediate
        res = await s.execute(  # compare-and-set: of two racing writers exactly one matches `status = cur`
            update(Order).where(Order.id == order_id, Order.status == cur).values(**values)
            .execution_options(synchronize_session=False)
        )
        if res.rowcount != 1:
            await s.rollback()
            raise AppError(409, "concurrent_modification", "Order was modified concurrently, please retry")
        s.add(OrderEvent(order_id=order_id, type="status_changed",
                         data={"from": cur, "to": new_status, "by": principal.role, "actor_id": principal.id}))
        await s.commit()
        order = (await s.execute(select(Order).where(Order.id == order_id).execution_options(populate_existing=True))).scalar_one()
    await after_transition(order)
    return order


async def after_transition(o: Order) -> None:
    """Side effects that must happen only after the transaction committed."""
    await set_order_meta(o)
    await events.publish(o.id, "status", {"order_id": o.id, "status": o.status, "at": utcnow().isoformat()})
    if o.status == READY:
        await dispatch.enqueue_dispatch(o.id)  # asynchronous: the HTTP request never waits for dispatch
    elif o.status in TERMINAL:
        await dispatch.cancel_active_offers(o.id)
        if o.rider_id:
            await dispatch.release_assignment(o.id, o.rider_id)
        await rds.expire(k.order_meta(o.id), 3600)
