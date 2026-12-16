from __future__ import annotations

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


def create_pool(database_url: str, min_size: int = 2, max_size: int = 16) -> ConnectionPool:
    """Create a psycopg3 connection pool configured with dict_row support on demand."""
    return ConnectionPool(
        conninfo=database_url,
        min_size=min_size,
        max_size=max_size,
        kwargs={"autocommit": True},
        open=True,
    )


def dict_cursor(conn):
    """Return a cursor yielding dicts."""
    return conn.cursor(row_factory=dict_row)
