"""Runtime settings loaded from the environment."""

from functools import lru_cache
import os

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=None if os.getenv("PYTEST_RUNNING") else ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    api_key: str = Field(min_length=8)
    database_url: str = "postgresql+psycopg://postgres:postgres@postgres:5432/document_processor"
    redis_url: str = "redis://redis:6379/0"

    storage_backend: str = "local"
    storage_local_root: str = "/data/documents"

    max_documents_per_batch: int = Field(default=1000, ge=1)
    max_document_bytes: int = Field(default=15 * 1024 * 1024, ge=1)
    max_zip_bytes: int = Field(default=15 * 1024 * 1024 * 1024, ge=1)
    max_uncompressed_bytes: int = Field(default=15 * 1024 * 1024 * 1024, ge=1)

    worker_concurrency: int = Field(default=4, ge=1)
    extraction_backend: str = "mock"
    extraction_timeout_s: float = Field(default=30, gt=0)
    extraction_max_attempts: int = Field(default=3, ge=1)
    extraction_http_url: str | None = None
    lease_seconds: int = Field(default=90, ge=1)

    log_level: str = "INFO"
    celery_task_always_eager: bool = False

    mock_latency_ms_min: int = Field(default=20, ge=0)
    mock_latency_ms_max: int = Field(default=80, ge=0)
    mock_failure_rate: float = Field(default=0, ge=0, le=1)
    mock_timeout_rate: float = Field(default=0, ge=0, le=1)


@lru_cache
def get_settings() -> Settings:
    return Settings()
