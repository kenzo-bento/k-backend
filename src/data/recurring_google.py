"""Links between recurring tasks and their recurring Google events.

The schema lives in backend/migrations (0004_recurring_exceptions.sql).
``recurring_google_map`` has no foreign key, like ``map``: Google sync
must still see a link whose recurring task is gone. ``recurring_google_cleanup``
holds per-occurrence events left over from before occurrences were expanded
on read, for service.recurring.migrate_google to delete.
"""

from data import Connection
from error import Missing


def get_event_id(conn: Connection, user_id: int, recurring_task_id: int) -> str:
    row = conn.execute(
        "SELECT google_event_id FROM recurring_google_map WHERE user_id = %s AND recurring_task_id = %s",
        (user_id, recurring_task_id),
    ).fetchone()
    if row is None:
        raise Missing(msg=f"Recurring task {recurring_task_id} has no Google event")
    return row[0]


def get_recurring_task_id(conn: Connection, user_id: int, google_event_id: str) -> int:
    row = conn.execute(
        "SELECT recurring_task_id FROM recurring_google_map WHERE user_id = %s AND google_event_id = %s",
        (user_id, google_event_id),
    ).fetchone()
    if row is None:
        raise Missing(msg=f"Google event {google_event_id} is not a K. series")
    return row[0]


def create(conn: Connection, user_id: int, recurring_task_id: int, google_event_id: str) -> None:
    """Link a recurring task to its Google event, replacing an older link."""
    conn.execute(
        "DELETE FROM recurring_google_map WHERE user_id = %s AND recurring_task_id = %s",
        (user_id, recurring_task_id),
    )
    conn.execute(
        """
        INSERT INTO recurring_google_map (user_id, recurring_task_id, google_event_id)
        VALUES (%s, %s, %s)
        ON CONFLICT (user_id, google_event_id) DO UPDATE SET recurring_task_id = excluded.recurring_task_id
        """,
        (user_id, recurring_task_id, google_event_id),
    )


def delete_by_rule(conn: Connection, user_id: int, recurring_task_id: int) -> None:
    conn.execute(
        "DELETE FROM recurring_google_map WHERE user_id = %s AND recurring_task_id = %s",
        (user_id, recurring_task_id),
    )


def delete_all(conn: Connection, user_id: int) -> None:
    conn.execute("DELETE FROM recurring_google_map WHERE user_id = %s", (user_id,))


def get_cleanup(conn: Connection) -> list[tuple[int, str]]:
    """Leftover per-occurrence events still to delete, as (user_id, event_id)."""
    return conn.execute(
        "SELECT user_id, google_event_id FROM recurring_google_cleanup ORDER BY user_id"
    ).fetchall()


def clear_cleanup(conn: Connection, user_id: int, google_event_id: str) -> None:
    conn.execute(
        "DELETE FROM recurring_google_cleanup WHERE user_id = %s AND google_event_id = %s",
        (user_id, google_event_id),
    )


def unlinked_active_rule_ids(conn: Connection, user_id: int, today) -> list[int]:
    """Ids of the user's recurring tasks that haven't ended and have no
    Google event yet."""
    rows = conn.execute(
        """
        SELECT r.id FROM recurring_task r
        WHERE r.user_id = %(user_id)s AND (r.end_date IS NULL OR r.end_date >= %(today)s)
          AND NOT EXISTS (SELECT 1 FROM recurring_google_map m
                          WHERE m.user_id = r.user_id AND m.recurring_task_id = r.id)
        ORDER BY r.id
        """,
        {"user_id": user_id, "today": today},
    ).fetchall()
    return [row[0] for row in rows]
