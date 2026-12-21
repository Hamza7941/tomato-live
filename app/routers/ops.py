from collections import Counter

from fastapi import APIRouter, Depends
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Order
from app.security import Principal, require_roles
from app.services.state_machine import TERMINAL
from app.services.support import classify_orders

router = APIRouter(prefix="/ops", tags=["ops"])


@router.get("/delays", summary="Delay reasons for all active orders (admin)")
async def delays(limit: int = 500, include_on_track: bool = False, _: Principal = Depends(require_roles("admin"))):
    async with SessionLocal() as s:
        orders = (await s.execute(
            select(Order).where(Order.status.notin_(list(TERMINAL))).order_by(Order.created_at.desc()).limit(min(limit, 2000))
        )).scalars().all()
    verdicts = await classify_orders(orders)
    counts = Counter(v["reason"] for v in verdicts.values())
    rows = [{"order_id": oid, "status": v["stage"], "reason": v["reason"], "elapsed_s": v["elapsed_s"], "evidence": v["evidence"]}
            for oid, v in verdicts.items() if include_on_track or v["reason"] != "on_track"]
    return {"active_orders": len(orders), "by_reason": dict(counts), "orders": rows}
