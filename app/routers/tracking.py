import json

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from app import keys as k
from app.db import SessionLocal
from app.errors import AppError
from app.models import Order
from app.rds import rds
from app.security import principal_from_token
from app.services.orders import can_view
from app.services.state_machine import TERMINAL
from app.services.tracking import build_snapshot

router = APIRouter(prefix="/orders", tags=["tracking"])


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


@router.get("/{order_id}/track", summary="Live tracking (Server-Sent Events)",
            description="Events: `snapshot` (first), `status`, `assigned`, `offer`, `location` (rider position + ETA, every ping), `end`. "
                        "Auth: `Authorization: Bearer <jwt>` or `?token=<jwt>` (browsers' EventSource cannot set headers).")
async def track(order_id: str, request: Request, token: str | None = Query(default=None)):
    auth = request.headers.get("authorization", "")
    raw = auth[7:] if auth.lower().startswith("bearer ") else token
    if not raw:
        raise AppError(401, "unauthorized", "Missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    principal = principal_from_token(raw)
    async with SessionLocal() as s:
        order = await s.get(Order, order_id)
    if order is None:
        raise AppError(404, "order_not_found", "Order not found")
    if not can_view(order, principal):
        raise AppError(403, "forbidden", "You do not have access to this order")

    async def stream():
        pubsub = rds.pubsub()
        await pubsub.subscribe(k.order_chan(order_id))  # subscribe first, snapshot second: no event can fall in the gap
        try:
            async with SessionLocal() as s:
                current = await s.get(Order, order_id)
            yield _sse("snapshot", await build_snapshot(current))
            if current.status in TERMINAL:
                yield _sse("end", {"status": current.status})
                return
            idle = 0
            while True:
                if await request.is_disconnected():
                    break
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg is None:
                    idle += 1
                    if idle >= 15:
                        idle = 0
                        yield ": keepalive\n\n"
                    continue
                idle = 0
                payload = json.loads(msg["data"])
                yield _sse(payload["type"], payload["data"])
                if payload["type"] == "status" and payload["data"].get("status") in TERMINAL:
                    yield _sse("end", {"status": payload["data"]["status"]})
                    break
        finally:
            await pubsub.unsubscribe(k.order_chan(order_id))
            await pubsub.aclose()

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"})
