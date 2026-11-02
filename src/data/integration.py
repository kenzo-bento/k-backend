from datetime import datetime, timezone
from sqlite3 import Connection


def create_tables(conn: Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS google_integration (
            user_id INTEGER PRIMARY KEY,
            refresh_token TEXT NOT NULL,
            calendar_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            sync_token TEXT
        )
    """)


def row_to_dict(row: tuple) -> dict:
    return {
        "user_id": row[0],
        "refresh_token": row[1],
        "calendar_id": row[2],
        "created_at": datetime.fromisoformat(row[3]),
        "updated_at": datetime.fromisoformat(row[4]),
        "sync_token": row[5],
    }


def get_integration(conn: Connection, user_id: int) -> dict | None:
    """Return the user's Google integration, or None if not connected.

    ``refresh_token`` is returned exactly as stored, i.e. encrypted; the
    service layer owns encryption.
    """
    qry = """
        SELECT user_id, refresh_token, calendar_id, created_at, updated_at,
               sync_token
        FROM google_integration
        WHERE user_id = :user_id
    """
    row = conn.execute(qry, {"user_id": user_id}).fetchone()
    return row_to_dict(row) if row else None


def set_sync_token(
    conn: Connection,
    user_id: int,
    sync_token: str | None,
) -> bool:
    """Store the Calendar API sync token; None forces a full sync next time.

    The caller owns the transaction. Returns False if the user has no
    integration.
    """
    qry = """
        UPDATE google_integration
        SET sync_token = :sync_token
        WHERE user_id = :user_id
    """
    curs = conn.execute(qry, {"user_id": user_id, "sync_token": sync_token})
    return curs.rowcount == 1


def upsert_integration(
    conn: Connection,
    user_id: int,
    refresh_token: str,
    calendar_id: str,
) -> dict:
    """Insert or replace the user's integration; the caller owns the transaction.

    Reconnecting keeps the original ``created_at``.
    """
    now = datetime.now(timezone.utc).isoformat()

    qry = """
        INSERT INTO google_integration
        (user_id, refresh_token, calendar_id, created_at, updated_at)
        VALUES (:user_id, :refresh_token, :calendar_id, :now, :now)
        ON CONFLICT(user_id) DO UPDATE SET
            refresh_token = excluded.refresh_token,
            calendar_id = excluded.calendar_id,
            updated_at = excluded.updated_at
    """

    conn.execute(qry, {
        "user_id": user_id,
        "refresh_token": refresh_token,
        "calendar_id": calendar_id,
        "now": now,
    })

    return get_integration(conn, user_id)


def delete_integration(conn: Connection, user_id: int) -> bool:
    """Remove the user's integration. Returns False if there was none."""
    qry = "DELETE FROM google_integration WHERE user_id = :user_id"
    curs = conn.execute(qry, {"user_id": user_id})
    return curs.rowcount == 1
