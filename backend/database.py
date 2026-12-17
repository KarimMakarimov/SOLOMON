"""PostgreSQL access: connection pool, direct connections and start-up.

Credentials come from ``backend/.env`` (``DB_HOST``, ``DB_PORT``,
``DB_NAME``, ``DB_USER``, ``DB_PASSWORD``).

While the API runs (FastAPI lifespan, ``start()``), ``get_connection()``
borrows from a ``psycopg_pool.ConnectionPool`` (roadmap 3.8, owner
decision): connections are checked before use, re-opened after a PostgreSQL
restart, and a caller waits at most ``SOLOMON_DB_POOL_TIMEOUT_S`` for a free
one. Without a pool (tests, scripts) it opens a direct connection. Both are
used the same way::

    with get_connection() as connection:
        connection.execute(...)

and commit on success, roll back on an exception.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import psycopg
from dotenv import load_dotenv
from psycopg_pool import ConnectionPool

load_dotenv()

logger = logging.getLogger("solomon.database")

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": int(os.getenv("DB_PORT", "5432")),
    "dbname": os.getenv("DB_NAME"),
    "user": os.getenv("DB_USER"),
    "password": os.getenv("DB_PASSWORD"),
}

_pool: ConnectionPool | None = None


def _config() -> dict[str, Any]:
    if not all(DB_CONFIG.values()):
        raise ValueError("Database configuration is incomplete. Check .env")
    return dict(DB_CONFIG)


def connect_direct(**kwargs: Any) -> psycopg.Connection:
    """A new connection outside the pool (migrations, scripts, tests)."""

    return psycopg.connect(**_config(), **kwargs)


def get_connection():
    """Context manager yielding a connection: pooled while the API runs."""

    if _pool is not None:
        return _pool.connection()
    return connect_direct()


def open_pool(min_size: int, max_size: int, timeout_s: float) -> ConnectionPool:
    """Open the shared pool and wait until ``min_size`` connections work."""

    global _pool
    if _pool is not None:
        raise RuntimeError("The database pool is already open.")
    pool = ConnectionPool(
        kwargs=_config(),
        min_size=min_size,
        max_size=max_size,
        timeout=timeout_s,
        check=ConnectionPool.check_connection,
        name="solomon",
        open=False,
    )
    pool.open(wait=True, timeout=timeout_s)
    _pool = pool
    return pool


def close_pool() -> None:
    global _pool
    pool, _pool = _pool, None
    if pool is not None:
        pool.close()


def pool_stats() -> dict[str, int] | None:
    return None if _pool is None else dict(_pool.get_stats())


def start(settings) -> dict[str, Any]:
    """Apply pending migrations, then open the pool. Called by the API lifespan."""

    from migrations import apply

    with connect_direct(autocommit=True) as connection:
        migration = apply(connection)
    open_pool(settings.db_pool_min_size, settings.db_pool_max_size, settings.db_pool_timeout_s)
    return {
        **migration,
        "pool_min_size": settings.db_pool_min_size,
        "pool_max_size": settings.db_pool_max_size,
    }


def stop() -> None:
    close_pool()


if __name__ == "__main__":
    try:
        with get_connection() as connection:
            connection.execute("SELECT 1")
        print("SOLOMON database connected successfully!")
    except Exception as error:
        print(f"Database connection failed: {error}")
