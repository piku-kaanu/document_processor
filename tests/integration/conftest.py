"""Integration tests use PostgreSQL. Start it with: docker compose up -d postgres redis"""

from pathlib import Path

import pytest
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def migrated():
    from alembic import command
    from alembic.config import Config

    from tests.integration.database import ensure_database

    try:
        ensure_database()
        command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
    except Exception as exc:
        pytest.skip(
            f"PostgreSQL is not available ({exc}). Start it with: docker compose up -d postgres redis"
        )
    yield
    from app.db.session import dispose_engine

    dispose_engine()


@pytest.fixture(autouse=True)
def isolated_storage(tmp_path, monkeypatch, migrated):
    from app.core.config import get_settings
    from app.db.session import get_engine

    monkeypatch.setattr(get_settings(), "storage_local_root", str(tmp_path / "docs"))
    monkeypatch.setattr(get_settings(), "mock_failure_rate", 0)
    monkeypatch.setattr(get_settings(), "mock_timeout_rate", 0)
    monkeypatch.setattr(get_settings(), "mock_latency_ms_min", 0)
    monkeypatch.setattr(get_settings(), "mock_latency_ms_max", 0)
    yield
    with get_engine().begin() as connection:
        connection.execute(text("TRUNCATE TABLE batches CASCADE"))


@pytest.fixture
def client(isolated_storage):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as test_client:
        yield test_client
