import redis
from fastapi import APIRouter
from sqlalchemy import text

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.session import get_engine

router = APIRouter(tags=["health"])


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready")
def ready() -> dict[str, str]:
    settings = get_settings()
    try:
        with get_engine().connect() as connection:
            connection.execute(text("SELECT 1"))
        client = redis.Redis.from_url(
            settings.redis_url,
            socket_connect_timeout=2,
            socket_timeout=2,
        )
        try:
            client.ping()
        finally:
            client.close()
    except Exception as exc:
        raise AppError(
            "not_ready",
            "Dependencies are not ready.",
            status_code=503,
            details={"reason": exc.__class__.__name__},
        ) from exc
    return {"status": "ready"}
