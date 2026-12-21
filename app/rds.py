import redis.asyncio as aioredis

from app.config import settings

rds: aioredis.Redis = aioredis.from_url(settings.redis_url, decode_responses=True, max_connections=200)
