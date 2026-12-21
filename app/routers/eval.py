import math
import random
import uuid

from fastapi import APIRouter

from app.db import SessionLocal
from app.errors import AppError
from app.config import settings
from app.models import User
from app.schemas import ActorsIn
from app.security import create_token

router = APIRouter(prefix="/eval", tags=["eval"], include_in_schema=True)


def _jitter(lat: float, lng: float, radius_km: float = 2.0) -> tuple[float, float]:
    r = radius_km * math.sqrt(random.random())
    theta = random.random() * 2 * math.pi
    return (
        max(-90.0, min(90.0, lat + (r * math.cos(theta)) / 110.574)),
        lng + (r * math.sin(theta)) / (111.320 * max(0.05, math.cos(math.radians(lat)))),
    )


@router.post("/actors", summary="Test hook: bulk-create riders, restaurants and customers with JWTs (needs ENABLE_EVAL=1)")
async def make_actors(body: ActorsIn):
    if not settings.enable_eval:
        raise AppError(404, "not_found", "Not Found")
    users: list[User] = []
    for role, count in (("rider", body.riders), ("restaurant", body.restaurants), ("customer", body.customers)):
        for i in range(count):
            lat, lng = _jitter(body.near.lat, body.near.lng)
            users.append(User(role=role, email=f"{role}-{uuid.uuid4().hex[:12]}@eval.local", name=f"eval {role} {i + 1}",
                              lat=lat, lng=lng, capacity=body.rider_capacity if role == "rider" else 2))
    async with SessionLocal() as s:
        s.add_all(users)
        await s.commit()

    def pick(role, with_cap=False):
        out = []
        for u in (u for u in users if u.role == role):
            row = {"id": u.id, "token": create_token(u.id, u.role, ttl_s=86400)}
            if with_cap:
                row["capacity"] = u.capacity
            row.update({"lat": u.lat, "lng": u.lng})
            out.append(row)
        return out

    return {"riders": pick("rider", True), "restaurants": pick("restaurant"), "customers": pick("customer")}
