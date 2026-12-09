"""Test environment. Must run before application modules are imported."""

import os

os.environ["PYTEST_RUNNING"] = "1"
os.environ["API_KEY"] = "test-api-key"
os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://postgres:postgres@localhost:5432/document_processor_test",
)
os.environ["REDIS_URL"] = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/0")
os.environ["CELERY_TASK_ALWAYS_EAGER"] = "true"
os.environ["MOCK_LATENCY_MS_MIN"] = "0"
os.environ["MOCK_LATENCY_MS_MAX"] = "0"
os.environ["MOCK_FAILURE_RATE"] = "0"
os.environ["MOCK_TIMEOUT_RATE"] = "0"
os.environ["LOG_LEVEL"] = "WARNING"
os.environ["EXTRACTION_BACKEND"] = "mock"
os.environ["STORAGE_BACKEND"] = "local"
os.environ.setdefault("STORAGE_LOCAL_ROOT", "./data/pytest-storage")

API_KEY = "test-api-key"
