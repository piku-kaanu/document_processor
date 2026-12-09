"""Create the test database if the server is up and the name is a plain identifier."""

import os
import re

import psycopg
from psycopg import sql


def ensure_database() -> None:
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)
    base, dbname = url.rsplit("/", 1)
    dbname = dbname.split("?", 1)[0]
    if not re.fullmatch(r"[A-Za-z0-9_]+", dbname):
        raise RuntimeError(f"Refusing to create database named {dbname!r}")
    admin = base + "/postgres"
    with psycopg.connect(admin, autocommit=True, connect_timeout=3) as connection:
        exists = connection.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,)).fetchone()
        if exists is None:
            connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
