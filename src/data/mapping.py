from datetime import datetime, timezone
from sqlite3 import Connection
from error import Missing

def create_tables(conn: Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS map (
            user_id INTEGER NOT NULL,
            task_id INTEGER NOT NULL,
            google_event_id TEXT NOT NULL,
            PRIMARY KEY (user_id, google_event_id)
            UNIQUE (user_id, task_id)
        )
    """)

def get_task_id(conn: Connection, user_id: int, google_event_id: str) -> int:
    qry = """SELECT task_id FROM map WHERE user_id =:user_id AND google_event_id =:google_event_id"""
    params = {"user_id": user_id, "google_event_id" : google_event_id}
    row = conn.execute(qry, params).fetchone()
    if row is None:
        raise Missing(msg = f"Google Event {google_event_id} not found")
    return row[0] # task_id


def get_google_event_id(conn: Connection, user_id: int, task_id: int) -> str:
    qry = """
        SELECT google_event_id
        FROM map
        WHERE user_id = :user_id
        AND task_id = :task_id
    """
    params = {
        "user_id": user_id,
        "task_id": task_id
    }

    row = conn.execute(qry, params).fetchone()

    if row is None:
        raise Missing(msg=f"Task {task_id} has no associated Google Calendar event")

    return row[0] #google_event_id

def create(
    conn: Connection,
    user_id: int,
    task_id: int,
    google_event_id: str,
) -> None:
    """Link a task to a Google event; a link that already exists is kept.

    Both the sync and the outbound push may record the same link, so a
    repeat insert is not an error.
    """
    qry = """
        INSERT OR IGNORE INTO map (
            user_id,
            task_id,
            google_event_id
        )
        VALUES (
            :user_id,
            :task_id,
            :google_event_id
        )
    """

    params = {
        "user_id": user_id,
        "task_id": task_id,
        "google_event_id": google_event_id,
    }

    conn.execute(qry, params)

    return None

def delete_by_event(conn: Connection, user_id: int, google_event_id: str) -> bool:
    qry = "DELETE FROM map WHERE user_id = :user_id AND google_event_id = :google_event_id"
    params = {"user_id": user_id, "google_event_id": google_event_id}
    curs = conn.execute(qry, params)
    return curs.rowcount == 1

def delete_by_task(conn: Connection, user_id: int, task_id: int) -> bool:
    qry = "DELETE FROM map WHERE user_id = :user_id AND task_id = :task_id"
    params = {"user_id": user_id, "task_id": task_id}
    curs = conn.execute(qry, params)
    return curs.rowcount == 1

def delete_all(conn: Connection, user_id: int) -> int:
    """Drop every task/event link for the user; returns how many were removed."""
    qry = "DELETE FROM map WHERE user_id = :user_id"
    curs = conn.execute(qry, {"user_id": user_id})
    return curs.rowcount