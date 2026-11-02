import os
from collections.abc import Iterator
from pathlib import Path
from sqlite3 import connect, Connection, IntegrityError

__all__ = [
    "Connection",
    "IntegrityError",
    "db",
    "get_db",
    "init_db",
]


def get_db(name: str | None = None) -> Connection:
    """Return a new connection to the SQLite database file.

    Every caller owns the connection it receives and must close it.
    """
    if not name:
        top_dir = Path(__file__).resolve().parents[2]
        db_dir = top_dir / "db"
        db_dir.mkdir(parents=True, exist_ok=True)
        db_name = "k.db"
        db_path = str(db_dir / db_name)
        name = os.getenv("SQLITE_DB", db_path)

    conn = connect(name, check_same_thread = False, timeout = 30)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")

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
    """Create the schema once, on a dedicated connection."""
    from data import integration, profile, task, user, watch_channels, mapping, xtasks, evaluation, project, progress, habit

    conn = get_db()

    try:
        for module in (user, task, profile, integration, watch_channels, mapping, xtasks, evaluation, project, progress, habit):
            module.create_tables(conn)
        conn.commit()
    finally:
        conn.close()
