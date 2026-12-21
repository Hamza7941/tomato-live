import json
import logging
import time
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Header, Request
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import settings
from app.db import SessionLocal
from app.errors import AppError
from app.models import Order, OrderEvent, PaymentEvent, utcnow
from app.services import orders as order_svc
from app.services import signature

log = logging.getLogger("tomato.payments")
router = APIRouter(prefix="/payments", tags=["payments"])


@router.post("/webhook", summary="Mock payment provider webhook (HMAC-SHA256 signed)")
async def webhook(request: Request, x_signature: str | None = Header(default=None, alias="X-Signature")):
    raw = await request.body()  # the signature covers the exact raw bytes, never re-serialised JSON
    ok, reason = signature.verify(settings.webhook_secret, x_signature, raw, time.time(), settings.webhook_tolerance_s)
    if not ok:
        log.warning("webhook rejected: %s", reason)
        raise AppError(401, "invalid_signature", f"Webhook signature rejected ({reason})")

    try:
        evt = json.loads(raw)
        evt_id, evt_type = str(evt["id"]), str(evt["type"])
        if not evt_id:
            raise ValueError
        if evt_type != "payment.succeeded":
            return {"status": "ignored", "reason": "unsupported_event_type"}
        order_id = str(evt["data"]["order_id"])
        amount = Decimal(str(evt["data"]["amount"])).quantize(Decimal("0.01"))
    except (ValueError, KeyError, TypeError, InvalidOperation):
        raise AppError(400, "invalid_payload", "Webhook body must contain id, type and data.{order_id, amount}")

    async with SessionLocal() as s:
        order = await s.get(Order, order_id)
        if order is None:
            raise AppError(404, "order_not_found", "Unknown order for this payment")
        if amount != order.total:
            raise AppError(422, "amount_mismatch", "Paid amount does not match the order total",
                           {"expected": float(order.total), "received": float(amount)})
        # 1. event-id uniqueness: a replayed event can never be processed twice
        ins = await s.execute(pg_insert(PaymentEvent).values(id=evt_id, order_id=order_id, amount=amount).on_conflict_do_nothing())
        if ins.rowcount == 0:
            await s.rollback()
            return {"status": "duplicate", "event_id": evt_id}
        # 2. compare-and-set: PENDING + PLACED -> PAID + ACCEPTED, once, even for two different event ids
        now = utcnow()
        upd = await s.execute(
            update(Order).where(Order.id == order_id, Order.payment_status == "PENDING", Order.status == "PLACED")
            .values(payment_status="PAID", status="ACCEPTED", accepted_at=now, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if upd.rowcount == 1:
            s.add(OrderEvent(order_id=order_id, type="payment_succeeded", data={"event_id": evt_id, "amount": str(amount)}))
            s.add(OrderEvent(order_id=order_id, type="status_changed", data={"from": "PLACED", "to": "ACCEPTED", "by": "payment"}))
            result = "processed"
        else:
            result = "already_paid" if order.payment_status == "PAID" else "ignored_order_not_payable"
        await s.commit()
        fresh = (await s.execute(select(Order).where(Order.id == order_id).execution_options(populate_existing=True))).scalar_one()
    if result == "processed":
        await order_svc.after_transition(fresh)
    return {"status": result, "event_id": evt_id, "order_status": fresh.status}
