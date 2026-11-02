from datetime import datetime, timezone
from sqlite3 import Connection

from model.task import Task


def create_tables(conn: Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS xtasks (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            completed INTEGER NOT NULL,
            priority INTEGER NOT NULL,
            fixed INTEGER NOT NULL,
            category TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            google_event_id TEXT,
            deleted_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS xtasks_user_event
        ON xtasks (user_id, google_event_id)
    """)


def create(
    conn: Connection,
    user_id: int,
    task: Task,
    google_event_id: str | None,
) -> None:
    """Archive a task that is about to be deleted; the caller owns the transaction.

    ``google_event_id`` is the event the task was linked to, if any. Google
    sync checks it so a deleted task's event is never imported again.
    """
    qry = """
        INSERT OR REPLACE INTO xtasks
        (id, user_id, name, start_time, end_time, completed, priority,
         fixed, category, updated_at, google_event_id, deleted_at)
        VALUES (:id, :user_id, :name, :start_time, :end_time, :completed,
                :priority, :fixed, :category, :updated_at, :google_event_id,
                :deleted_at)
    """
    params = {
        "id": task.id,
        "user_id": user_id,
        "name": task.name,
        "start_time": task.start_time.isoformat(),
        "end_time": task.end_time.isoformat(),
        "completed": task.completed,
        "priority": task.priority,
        "fixed": task.fixed,
        "category": task.category,
        "updated_at": task.updated_at.isoformat(),
        "google_event_id": google_event_id,
        "deleted_at": datetime.now(timezone.utc).isoformat(),
    }
    conn.execute(qry, params)


def is_deleted_event(conn: Connection, user_id: int, google_event_id: str) -> bool:
    """Whether this Google event belonged to a task the user deleted."""
    qry = """
        SELECT 1 FROM xtasks
        WHERE user_id = :user_id AND google_event_id = :google_event_id
        LIMIT 1
    """
    params = {"user_id": user_id, "google_event_id": google_event_id}
    return conn.execute(qry, params).fetchone() is not None
