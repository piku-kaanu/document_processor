from pathlib import Path

from app.core.config import get_settings
from app.storage.base import Storage
from app.storage.local import LocalStorage


def get_storage() -> Storage:
    settings = get_settings()
    if settings.storage_backend != "local":
        raise RuntimeError(
            f"Storage backend '{settings.storage_backend}' is not implemented. Use STORAGE_BACKEND=local."
        )
    return LocalStorage(Path(settings.storage_local_root))


__all__ = ["LocalStorage", "Storage", "get_storage"]
