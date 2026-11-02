from datetime import datetime, timezone
from sqlite3 import Connection


def create_tables(conn: Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS google_watch_channels (
            user_id INTEGER PRIMARY KEY,
            channel_id TEXT NOT NULL UNIQUE,
            resource_id TEXT NOT NULL,
            channel_token TEXT NOT NULL,
            expiration INTEGER NOT NULL
        )
    """)


def row_to_dict(row: tuple) -> dict:
    return {
        "user_id": row[0],
        "channel_id": row[1],
        "resource_id": row[2],
        "channel_token": row[3],
        "expiration": row[4],
    }


def get_by_channel_id(conn: Connection, channel_id: str) -> dict | None:
    """Return the watch channel with this ID, or None if there is none."""
    qry = """
        SELECT user_id, channel_id, resource_id, channel_token, expiration
        FROM google_watch_channels
        WHERE channel_id = :channel_id
    """
    row = conn.execute(qry, {"channel_id": channel_id}).fetchone()
    return row_to_dict(row) if row else None


def get_by_user_id(conn: Connection, user_id: int) -> dict | None:
    """Return the user's watch channel, or None if they have none."""
    qry = """
        SELECT user_id, channel_id, resource_id, channel_token, expiration
        FROM google_watch_channels
        WHERE user_id = :user_id
    """
    row = conn.execute(qry, {"user_id": user_id}).fetchone()
    return row_to_dict(row) if row else None


def get_expiring(conn: Connection, before: datetime) -> list[dict]:
    """Return channels that expire before ``before``, soonest first.

    Already-expired channels are included so they get replaced too.
    """
    if before.tzinfo is None or before.utcoffset() is None:
        before = before.replace(tzinfo=timezone.utc)

    qry = """
        SELECT user_id, channel_id, resource_id, channel_token, expiration
        FROM google_watch_channels
        WHERE expiration < :before
        ORDER BY expiration
    """
    before_ms = int(before.timestamp() * 1000)
    rows = conn.execute(qry, {"before": before_ms}).fetchall()
    return [row_to_dict(row) for row in rows]


def delete(conn: Connection, user_id: int) -> bool:
    """Remove the user's channel; the caller owns the transaction.

    Returns False if there was none. This only forgets the channel: stopping
    it at Google is the service layer's job.
    """
    qry = "DELETE FROM google_watch_channels WHERE user_id = :user_id"
    curs = conn.execute(qry, {"user_id": user_id})
    return curs.rowcount == 1


def create(
    conn: Connection,
    user_id: int,
    channel_id: str,
    resource_id: str,
    channel_token: str,
    expiration: int,
) -> dict:
    """Store the user's watch channel; the caller owns the transaction.

    A user has one channel at a time. Watching again (e.g. renewing before
    ``expiration``, in epoch milliseconds) replaces the previous channel, so
    notifications for the old channel ID no longer validate.
    """
    qry = """
        INSERT INTO google_watch_channels
        (user_id, channel_id, resource_id, channel_token, expiration)
        VALUES (:user_id, :channel_id, :resource_id, :channel_token, :expiration)
        ON CONFLICT(user_id) DO UPDATE SET
            channel_id = excluded.channel_id,
            resource_id = excluded.resource_id,
            channel_token = excluded.channel_token,
            expiration = excluded.expiration
    """

    conn.execute(qry, {
        "user_id": user_id,
        "channel_id": channel_id,
        "resource_id": resource_id,
        "channel_token": channel_token,
        "expiration": expiration,
    })

    return get_by_channel_id(conn, channel_id)

