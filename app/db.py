import asyncio
import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.models import Base

log = logging.getLogger("tomato")

engine = create_async_engine(
    settings.database_url, pool_size=settings.db_pool_size, max_overflow=settings.db_max_overflow, pool_pre_ping=True
)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_session():
    async with SessionLocal() as session:
        yield session


async def init_db(retries: int = 40) -> None:
    """Create tables. The advisory lock serialises concurrent starters (api + worker)."""
    for attempt in range(retries):
        try:
            async with engine.begin() as conn:
                await conn.execute(text("SELECT pg_advisory_xact_lock(727274)"))
                await conn.run_sync(Base.metadata.create_all)
            return
        except Exception as exc:  # database still booting
            log.warning("database not ready (%s), retry %s/%s", exc.__class__.__name__, attempt + 1, retries)
            await asyncio.sleep(1)
    raise RuntimeError("database unavailable")
