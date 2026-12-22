import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from sqlalchemy import select

from app import worker
from app.config import settings
from app.db import SessionLocal, init_db
from app.errors import install_error_handlers
from app.models import User
from app.rds import rds
from app.routers import auth, eval as eval_router, ops, orders, payments, riders, support, tracking
from app.security import hash_password
from app.services.ratelimit import rate_limit

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("tomato")

DESCRIPTION = """
Order dispatch and live tracking backend.

**Auth**: `POST /api/auth/register|login` returns a JWT (roles: customer, restaurant, rider, admin). Use *Authorize* above.

**Live tracking**: `GET /api/orders/{id}/track` is Server-Sent Events (see its description for event names).
"""


async def _seed_admin() -> None:
    if not (settings.admin_email and settings.admin_password):
        return
    async with SessionLocal() as s:
        exists = (await s.execute(select(User.id).where(User.email == settings.admin_email.lower()))).first()
        if not exists:
            s.add(User(role="admin", email=settings.admin_email.lower(), name="Admin",
                       password_hash=await hash_password(settings.admin_password)))
            await s.commit()
            log.info("seeded admin %s", settings.admin_email)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await _seed_admin()
    tasks: list[asyncio.Task] = []
    if settings.run_worker:
        await worker.ensure_group()
        tasks = worker.start_tasks()
        log.info("embedded dispatch worker started")
    yield
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await rds.aclose()


app = FastAPI(title="Tomato Live", version="1.0.0", description=DESCRIPTION, lifespan=lifespan,
              docs_url="/docs", openapi_url="/openapi.json", dependencies=[Depends(rate_limit)])
install_error_handlers(app)

for r in (auth.router, orders.router, tracking.router, riders.router, payments.router, support.router, ops.router, eval_router.router):
    app.include_router(r, prefix="/api")


@app.get("/health", tags=["meta"])
async def health():
    await rds.ping()
    async with SessionLocal() as s:
        await s.execute(select(1))
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
async def root():
    return {"status": "ok", "docs": "/docs"}