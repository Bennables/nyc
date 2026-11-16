"""Postgres connection pool and a minimal SQL-file migrator."""

from __future__ import annotations

import logging
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .settings import BACKEND_DIR, Settings

log = logging.getLogger("uvicorn.error")

MIGRATIONS_DIR = BACKEND_DIR / "migrations"
_MIGRATION_LOCK_KEY = 727_274  # arbitrary constant: serialises concurrent migrators


def _connect_kwargs(settings: Settings) -> dict[str, object]:
    kwargs: dict[str, object] = {"row_factory": dict_row}
    if settings.db_schema:
        kwargs["options"] = f"-c search_path={settings.db_schema}"
    return kwargs


def make_pool(settings: Settings, *, max_size: int = 10) -> ConnectionPool:
    pool = ConnectionPool(
        settings.database_url,
        kwargs=_connect_kwargs(settings),
        min_size=1,
        max_size=max_size,
        open=False,
    )
    pool.open(wait=True, timeout=10)
    return pool


def migrate(conn: psycopg.Connection, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply new *.sql files in name order, one transaction each. Returns the ones applied."""
    applied: list[str] = []
    with conn.transaction():
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
    for path in sorted(migrations_dir.glob("*.sql")):
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK_KEY,))
            if conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name = %s", (path.name,)
            ).fetchone():
                continue
            conn.execute(path.read_text())
            conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
            applied.append(path.name)
            log.info("Applied migration %s", path.name)
    return applied
