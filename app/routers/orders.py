from fastapi import APIRouter, Depends, Header
from fastapi.responses import JSONResponse

from app.errors import AppError
from app.schemas import OrderCreate, StatusIn
from app.security import Principal, get_principal, require_roles
from app.services import orders as svc
from app.services.tracking import build_snapshot

router = APIRouter(prefix="/orders", tags=["orders"])


@router.post("", status_code=201, summary="Place an order (idempotent via Idempotency-Key)")
async def create_order(
    body: OrderCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=255),
    principal: Principal = Depends(require_roles("customer")),
):
    order, replay = await svc.create_order(principal.id, body, idempotency_key.strip() if idempotency_key else None)
    return JSONResponse(svc.order_json(order), status_code=201, headers={"Idempotent-Replayed": "true"} if replay else None)


@router.post("/{order_id}/status", summary="Move an order through the state machine")
async def set_status(order_id: str, body: StatusIn, principal: Principal = Depends(get_principal)):
    order = await svc.transition_order(order_id, body.status, principal)
    return svc.order_json(order)


@router.get("/{order_id}", summary="Order details with rider position and ETA")
async def get_order(order_id: str, principal: Principal = Depends(get_principal)):
    order = await svc.load_order_for(order_id, principal)
    snap = await build_snapshot(order)
    return {**svc.order_json(order), "rider": snap["rider"], "eta_seconds": snap["eta_seconds"], "eta_at": snap["eta_at"]}
