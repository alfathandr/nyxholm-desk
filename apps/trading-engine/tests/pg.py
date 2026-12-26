"""PostgreSQL schemas for tests: one per path, so a store can be reopened by the same path.

``TEST_DATABASE_URL`` names a database whose user may create schemas. See docs/pengembangan.md.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from urllib.parse import quote

import psycopg

from app import db
from app.config import Settings

BASE_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://uji:uji@127.0.0.1:5433/uji")

_schemas: set[str] = set()
_opened: list[db.Database] = []
_admin: list[psycopg.Connection] = []
_init = db.Database.__init__


def _tracked_init(self: db.Database, url: str) -> None:
    _opened.append(self)
    _init(self, url)


db.Database.__init__ = _tracked_init  # type: ignore[method-assign]


def admin() -> psycopg.Connection:
    if not _admin:
        _admin.append(psycopg.connect(BASE_URL, autocommit=True))
        _admin[0].execute("SET client_min_messages = warning")
    return _admin[0]


def db_url(path: Path | str) -> str:
    schema = "t_" + hashlib.sha256(str(path).encode()).hexdigest()[:24]
    if schema not in _schemas:
        admin().execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        _schemas.add(schema)
    sep = "&" if "?" in BASE_URL else "?"
    return f"{BASE_URL}{sep}options={quote(f'-csearch_path={schema}')}"


def engine_settings(path: Path) -> Settings:
    return Settings.from_env({"TRADING_DATA_DIR": str(path), "TRADING_DATABASE_URL": db_url(path)})


def drop_all() -> None:
    for database in _opened:
        if hasattr(database, "_idle"):
            database.close()
    _opened.clear()
    for schema in _schemas:
        admin().execute(f"DROP SCHEMA {schema} CASCADE")
    _schemas.clear()
