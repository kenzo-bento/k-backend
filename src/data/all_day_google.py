"""Links between all-day tasks and their Google events, and the archive
the sync checks before importing.

The schema lives in backend/migrations/0007_all_day_tasks.sql.
``all_day_google_map`` has no foreign key, like ``map``: Google sync must
still see a link whose all-day task is gone. The caller owns every
transaction.
"""

from data import Connection
from error import Missing


def get_event_id(conn: Connection, user_id: int, all_day_task_id: int) -> str:
    row = conn.execute(
        "SELECT google_event_id FROM all_day_google_map WHERE user_id = %s AND all_day_task_id = %s",
        (user_id, all_day_task_id),
    ).fetchone()
    if row is None:
        raise Missing(msg=f"All-day task {all_day_task_id} has no Google event")
    return row[0]


def get_task_id(conn: Connection, user_id: int, google_event_id: str) -> int:
    row = conn.execute(
        "SELECT all_day_task_id FROM all_day_google_map WHERE user_id = %s AND google_event_id = %s",
        (user_id, google_event_id),
    ).fetchone()
    if row is None:
        raise Missing(msg=f"Google event {google_event_id} is not a K. all-day task")
    return row[0]


def create(conn: Connection, user_id: int, all_day_task_id: int, google_event_id: str) -> None:
    """Link an all-day task to its Google event, replacing an older link."""
    conn.execute(
        "DELETE FROM all_day_google_map WHERE user_id = %s AND all_day_task_id = %s",
        (user_id, all_day_task_id),
    )
    conn.execute(
        """
        INSERT INTO all_day_google_map (user_id, all_day_task_id, google_event_id)
        VALUES (%s, %s, %s)
        ON CONFLICT (user_id, google_event_id) DO UPDATE SET all_day_task_id = excluded.all_day_task_id
        """,
        (user_id, all_day_task_id, google_event_id),
    )


def delete_by_task(conn: Connection, user_id: int, all_day_task_id: int) -> None:
    conn.execute(
        "DELETE FROM all_day_google_map WHERE user_id = %s AND all_day_task_id = %s",
        (user_id, all_day_task_id),
    )


def delete_by_event(conn: Connection, user_id: int, google_event_id: str) -> None:
    conn.execute(
        "DELETE FROM all_day_google_map WHERE user_id = %s AND google_event_id = %s",
        (user_id, google_event_id),
    )


def delete_all(conn: Connection, user_id: int) -> None:
    conn.execute("DELETE FROM all_day_google_map WHERE user_id = %s", (user_id,))


def is_deleted_event(conn: Connection, user_id: int, google_event_id: str) -> bool:
    """Whether the event belonged to an all-day task the user deleted in K."""
    row = conn.execute(
        "SELECT 1 FROM xall_day_task WHERE user_id = %s AND google_event_id = %s LIMIT 1",
        (user_id, google_event_id),
    ).fetchone()
    return row is not None


def unlinked_to_push(conn: Connection) -> list[tuple[int, int]]:
    """(user_id, all_day_task_id) of every all-day task, not yet over, of a
    user connected to Google that has no Google event."""
    return conn.execute(
        """
        SELECT a.user_id, a.id FROM all_day_task a
        JOIN google_integration g ON g.user_id = a.user_id
        LEFT JOIN all_day_google_map m ON m.user_id = a.user_id AND m.all_day_task_id = a.id
        WHERE m.google_event_id IS NULL AND a.end_date >= current_date - 1
        ORDER BY a.user_id, a.id
        """
    ).fetchall()
