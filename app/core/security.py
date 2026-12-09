"""Shared API key check."""

import hashlib
import hmac

from fastapi import Header

from app.core.config import get_settings
from app.core.errors import AppError


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def require_api_key(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> None:
    expected = get_settings().api_key
    if not x_api_key or not hmac.compare_digest(_digest(x_api_key), _digest(expected)):
        raise AppError("unauthorized", "Missing or invalid API key.", status_code=401)
