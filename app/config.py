import os


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, "1" if default else "0").strip().lower() in {"1", "true", "yes", "on"}


def _db_url() -> str:
    url = os.getenv("DATABASE_URL", "postgresql+asyncpg://tomato:tomato@localhost:5432/tomato")
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://"):]
    return url


class Settings:
    database_url = _db_url()
    redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    db_pool_size = int(os.getenv("DB_POOL_SIZE", "20"))
    db_max_overflow = int(os.getenv("DB_MAX_OVERFLOW", "30"))

    jwt_secret = os.getenv("JWT_SECRET", "dev-secret-change-me")
    jwt_ttl_s = int(os.getenv("JWT_TTL_SECONDS", str(7 * 86400)))
    webhook_secret = os.getenv("WEBHOOK_SECRET", "whsec_aiopen_r2_test")
    webhook_tolerance_s = int(os.getenv("WEBHOOK_TOLERANCE_SECONDS", "300"))

    enable_eval = _bool("ENABLE_EVAL")
    run_worker = _bool("RUN_EMBEDDED_WORKER", True)
    admin_email = os.getenv("ADMIN_EMAIL", "")
    admin_password = os.getenv("ADMIN_PASSWORD", "")

    # dispatch
    dispatch_radius_km = float(os.getenv("DISPATCH_RADIUS_KM", "5"))
    dispatch_max_radius_km = float(os.getenv("DISPATCH_MAX_RADIUS_KM", "12"))
    offer_ttl_s = int(os.getenv("OFFER_TTL_SECONDS", "30"))
    dispatch_retry_s = float(os.getenv("DISPATCH_RETRY_SECONDS", "3"))
    dispatch_max_attempts = int(os.getenv("DISPATCH_MAX_ATTEMPTS", "200"))
    rider_offline_after_s = int(os.getenv("RIDER_OFFLINE_AFTER_SECONDS", "60"))

    # ETA model
    avg_speed_kmh = float(os.getenv("AVG_SPEED_KMH", "20"))
    road_factor = float(os.getenv("ROAD_FACTOR", "1.3"))
    prep_estimate_s = int(os.getenv("PREP_ESTIMATE_SECONDS", "900"))
    dispatch_estimate_s = int(os.getenv("DISPATCH_ESTIMATE_SECONDS", "120"))
    pickup_buffer_s = int(os.getenv("PICKUP_BUFFER_SECONDS", "120"))

    # rate limiting (per principal per minute)
    rate_limit_per_min = int(os.getenv("RATE_LIMIT_PER_MIN", "1200"))
    rate_limit_location_per_min = int(os.getenv("RATE_LIMIT_LOCATION_PER_MIN", "120"))
    rate_limit_orders_per_min = int(os.getenv("RATE_LIMIT_ORDERS_PER_MIN", "600"))

    # AI support
    anthropic_api_key = os.getenv("ANTHROPIC_API_KEY", "")
    anthropic_model = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")


settings = Settings()
