import os
from collections.abc import Iterator

import psycopg
from psycopg import IntegrityError

__all__ = [
    "Connection",
    "IntegrityError",
    "db",
    "get_db",
    "init_db",
]


class Connection(psycopg.Connection):
    """A Postgres connection whose ``with`` block is a unit of work.

    ``with conn:`` commits on success and rolls back on error, and leaves
    the connection open. Services rely on this, so it must not revert to
    psycopg's default, which closes the connection at the end of the block.
    """

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.closed:
            return
        if exc_type is None:
            self.commit()
        else:
            self.rollback()


def get_db(url: str | None = None) -> Connection:
    """Return a new connection to the Postgres database at DATABASE_URL.

    Every caller owns the connection it receives and must close it.
    ``DATABASE_SCHEMA``, if set, replaces the search_path, so tests can work
    in their own schema; Supabase's pooler ignores it in the URL.

    ``prepare_threshold=None`` turns off server-side prepared statements,
    which Supabase's transaction pooler (port 6543) does not support.
    """
    conn = Connection.connect(
        url or os.environ["DATABASE_URL"],
        prepare_threshold = None,
        connect_timeout = 30,
    )

    schema = os.getenv("DATABASE_SCHEMA")
    if schema:
        conn.execute("SELECT set_config('search_path', %s, false)", (schema,))
        conn.commit()

    return conn


def db() -> Iterator[Connection]:
    """FastAPI dependency: one connection per request.

    Services commit their own unit of work. If a request still has an
    uncommitted transaction when it ends, it is rolled back on error and
    committed on success, then the connection is closed. It is never
    shared between requests.
    """
    conn = get_db()

    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    """Apply any pending schema migrations; see ``data.migrate``."""
    from data.migrate import migrate

    conn = get_db()

    try:
        migrate(conn)
    finally:
        conn.close()
