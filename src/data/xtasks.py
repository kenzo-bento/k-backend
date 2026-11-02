from datetime import datetime, timezone

from data import Connection
from model.task import Task


# The schema lives in backend/migrations.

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
        INSERT INTO xtasks
        (id, user_id, name, start_time, end_time, completed, priority,
         fixed, category, updated_at, google_event_id, deleted_at)
        VALUES (%(id)s, %(user_id)s, %(name)s, %(start_time)s, %(end_time)s,
                %(completed)s, %(priority)s, %(fixed)s, %(category)s,
                %(updated_at)s, %(google_event_id)s, %(deleted_at)s)
        ON CONFLICT (id) DO UPDATE SET
            user_id = excluded.user_id,
            name = excluded.name,
            start_time = excluded.start_time,
            end_time = excluded.end_time,
            completed = excluded.completed,
            priority = excluded.priority,
            fixed = excluded.fixed,
            category = excluded.category,
            updated_at = excluded.updated_at,
            google_event_id = excluded.google_event_id,
            deleted_at = excluded.deleted_at
    """
    params = {
        "id": task.id,
        "user_id": user_id,
        "name": task.name,
        "start_time": task.start_time,
        "end_time": task.end_time,
        "completed": task.completed,
        "priority": task.priority,
        "fixed": task.fixed,
        "category": task.category,
        "updated_at": task.updated_at,
        "google_event_id": google_event_id,
        "deleted_at": datetime.now(timezone.utc),
    }
    conn.execute(qry, params)


def is_deleted_event(conn: Connection, user_id: int, google_event_id: str) -> bool:
    """Whether this Google event belonged to a task the user deleted."""
    qry = """
        SELECT 1 FROM xtasks
        WHERE user_id = %(user_id)s AND google_event_id = %(google_event_id)s
        LIMIT 1
    """
    params = {"user_id": user_id, "google_event_id": google_event_id}
    return conn.execute(qry, params).fetchone() is not None
