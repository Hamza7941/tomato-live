import logging
import time

from fastapi import Request

from app.config import settings
from app.errors import AppError
from app.rds import rds
from app.security import principal_from_token

log = logging.getLogger("tomato.ratelimit")
_EXEMPT = ("/docs", "/redoc", "/openapi.json", "/health", "/api/payments/webhook", "/api/eval")


async def rate_limit(request: Request) -> None:
    """Fixed-window counter per principal (or IP) per route group, kept in Redis. Fails open if Redis is down."""
    path = request.url.path
    if path.startswith(_EXEMPT):
        return
    ident = request.client.host if request.client else "anon"
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        try:
            ident = principal_from_token(auth[7:]).id
        except AppError:
            pass
    if path.endswith("/location"):
        group, limit = "loc", settings.rate_limit_location_per_min
    elif path == "/api/orders" and request.method == "POST":
        group, limit = "order", settings.rate_limit_orders_per_min
    else:
        group, limit = "all", settings.rate_limit_per_min
    window = int(time.time() // 60)
    key = f"rl:{group}:{ident}:{window}"
    try:
        pipe = rds.pipeline(transaction=False)
        pipe.incr(key)
        pipe.expire(key, 75)
        count, _ = await pipe.execute()
    except Exception as exc:
        log.warning("rate limiter unavailable: %s", exc)
        return
    if count > limit:
        retry = 60 - int(time.time() % 60)
        raise AppError(429, "rate_limited", f"Too many requests, retry in {retry}s",
                       {"limit_per_minute": limit}, headers={"Retry-After": str(retry)})
