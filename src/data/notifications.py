"""Push devices and the reminder delivery queue (migration 0006).

Every function takes the caller's connection and leaves the transaction to
the caller, like the rest of ``data``. Queue rows are claimed with
``FOR UPDATE SKIP LOCKED``, so any number of workers can run at once.
"""

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from uuid import UUID

from data import Connection
from error import Missing


# --- devices -----------------------------------------------------------------

@dataclass
class Device:
    id: int
    user_id: int
    platform: str               # "ios" or "web"
    installation_id: UUID
    token: str                  # APNs device token or Web Push endpoint
    p256dh: str | None = None
    auth: str | None = None
    apns_environment: str | None = None
    is_active: bool = True


DEVICE_COLUMNS = "id, user_id, platform, installation_id, token, p256dh, auth, apns_environment, is_active"


def _device(row) -> Device:
    return Device(*row)


class TokenOwnedElsewhere(Exception):
    """The installation is registered to another user with a different
    token: the caller can't prove it's the same device."""


def upsert_device(
    conn: Connection,
    user_id: int,
    platform: str,
    installation_id: UUID,
    token: str,
    p256dh: str | None = None,
    auth: str | None = None,
    apns_environment: str | None = None,
) -> Device:
    """Register or refresh this installation's push address for ``user_id``.

    The installation keeps one row: a rotated APNs token or a renewed Web
    Push subscription replaces the old one. A token can belong to one
    installation only, so another row holding it (an app reinstalled with a
    new installation id, a browser that lost its storage) is removed.

    Moving an installation to another account (sign out, sign in as someone
    else) is allowed when the caller presents the token already on file,
    which only the device itself has. Otherwise ``TokenOwnedElsewhere``.
    """
    existing = conn.execute(
        f"SELECT {DEVICE_COLUMNS} FROM push_devices WHERE platform = %s AND installation_id = %s FOR UPDATE",
        (platform, installation_id),
    ).fetchone()
    if existing is not None:
        current = _device(existing)
        if current.user_id != user_id and current.token != token:
            raise TokenOwnedElsewhere()

    conn.execute(
        "DELETE FROM push_devices WHERE platform = %s AND token = %s AND installation_id <> %s",
        (platform, token, installation_id),
    )
    row = conn.execute(
        f"""
        INSERT INTO push_devices
            (user_id, platform, installation_id, token, p256dh, auth, apns_environment)
        VALUES (%(user_id)s, %(platform)s, %(installation_id)s, %(token)s, %(p256dh)s, %(auth)s,
                %(apns_environment)s)
        ON CONFLICT (platform, installation_id) DO UPDATE SET
            user_id = excluded.user_id,
            token = excluded.token,
            p256dh = excluded.p256dh,
            auth = excluded.auth,
            apns_environment = excluded.apns_environment,
            is_active = true,
            last_error = NULL,
            updated_at = now()
        RETURNING {DEVICE_COLUMNS}
        """,
        {"user_id": user_id, "platform": platform, "installation_id": installation_id, "token": token,
         "p256dh": p256dh, "auth": auth, "apns_environment": apns_environment},
    ).fetchone()
    return _device(row)


def delete_device(conn: Connection, user_id: int, device_id: int) -> None:
    """Remove one of the user's devices; Missing if it isn't theirs."""
    curs = conn.execute("DELETE FROM push_devices WHERE id = %s AND user_id = %s", (device_id, user_id))
    if curs.rowcount != 1:
        raise Missing(msg=f"Device {device_id} not found")


def active_devices(conn: Connection, user_id: int) -> list[Device]:
    rows = conn.execute(
        f"SELECT {DEVICE_COLUMNS} FROM push_devices WHERE user_id = %s AND is_active ORDER BY id",
        (user_id,),
    ).fetchall()
    return [_device(row) for row in rows]


def has_active_device(conn: Connection, user_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM push_devices WHERE user_id = %s AND is_active LIMIT 1", (user_id,)
    ).fetchone()
    return row is not None


def users_with_active_devices(conn: Connection) -> list[int]:
    rows = conn.execute("SELECT DISTINCT user_id FROM push_devices WHERE is_active").fetchall()
    return [row[0] for row in rows]


def deactivate_device(conn: Connection, device_id: int, reason: str) -> None:
    """The push service says this address is gone (unregistered, expired)."""
    conn.execute(
        "UPDATE push_devices SET is_active = false, last_error = %s, updated_at = now() WHERE id = %s",
        (reason[:500], device_id),
    )


def deactivate_all(conn: Connection, user_id: int) -> int:
    """Sign out everywhere: no device gets this user's reminders until it
    registers again."""
    return conn.execute(
        "UPDATE push_devices SET is_active = false, last_error = 'Signed out everywhere', updated_at = now()"
        " WHERE user_id = %s AND is_active",
        (user_id,),
    ).rowcount


def set_apns_environment(conn: Connection, device_id: int, environment: str) -> None:
    conn.execute(
        "UPDATE push_devices SET apns_environment = %s, updated_at = now() WHERE id = %s",
        (environment, device_id),
    )


# --- queue -----------------------------------------------------------------------

@dataclass
class Reminder:
    """One logical reminder: what it's about, when to send it, what it says."""
    reminder_key: str
    scheduled_at: datetime
    starts_at: datetime
    payload: dict
    task_id: int | None = None
    recurring_task_id: int | None = None
    occurrence_date: date | None = None
    all_day_task_id: int | None = None


@dataclass
class Delivery:
    id: int
    user_id: int
    task_id: int | None
    recurring_task_id: int | None
    occurrence_date: date | None
    reminder_key: str
    scheduled_at: datetime
    starts_at: datetime
    status: str
    payload: dict
    attempt_count: int
    delivered_device_ids: list[int] = field(default_factory=list)
    all_day_task_id: int | None = None


DELIVERY_COLUMNS = (
    "id, user_id, task_id, recurring_task_id, occurrence_date, reminder_key, scheduled_at,"
    " starts_at, status, payload, attempt_count, delivered_device_ids, all_day_task_id"
)


def _delivery(row) -> Delivery:
    return Delivery(*row[:11], delivered_device_ids=list(row[11] or []), all_day_task_id=row[12])


def upsert_reminder(conn: Connection, user_id: int, reminder: Reminder) -> None:
    """Queue ``reminder`` unless it already is.

    The same item at the same time is the same row: a pending one gets the
    current wording, a cancelled one comes back (the change was undone), and
    a sent, failed or in-flight one is left alone so it never goes twice.
    """
    conn.execute(
        """
        INSERT INTO notification_deliveries
            (user_id, task_id, recurring_task_id, occurrence_date, all_day_task_id,
             reminder_key, scheduled_at, starts_at, payload, next_attempt_at)
        VALUES (%(user_id)s, %(task_id)s, %(recurring_task_id)s, %(occurrence_date)s,
                %(all_day_task_id)s, %(reminder_key)s, %(scheduled_at)s, %(starts_at)s,
                %(payload)s, %(scheduled_at)s)
        ON CONFLICT (reminder_key, scheduled_at) DO UPDATE SET
            payload = excluded.payload,
            starts_at = excluded.starts_at,
            next_attempt_at = CASE WHEN notification_deliveries.status = 'cancelled'
                                   THEN excluded.next_attempt_at
                                   ELSE notification_deliveries.next_attempt_at END,
            attempt_count = CASE WHEN notification_deliveries.status = 'cancelled'
                                 THEN 0 ELSE notification_deliveries.attempt_count END,
            last_error = CASE WHEN notification_deliveries.status = 'cancelled'
                              THEN NULL ELSE notification_deliveries.last_error END,
            status = 'pending',
            updated_at = now()
        WHERE notification_deliveries.status IN ('pending', 'cancelled')
          AND notification_deliveries.user_id = excluded.user_id
        """,
        {"user_id": user_id, "task_id": reminder.task_id, "recurring_task_id": reminder.recurring_task_id,
         "occurrence_date": reminder.occurrence_date, "all_day_task_id": reminder.all_day_task_id,
         "reminder_key": reminder.reminder_key,
         "scheduled_at": reminder.scheduled_at, "starts_at": reminder.starts_at,
         "payload": json.dumps(reminder.payload)},
    )


def future_pending(conn: Connection, user_id: int, after: datetime) -> list[tuple[int, str, datetime]]:
    """(id, reminder_key, scheduled_at) of the user's pending reminders due after ``after``."""
    return conn.execute(
        """
        SELECT id, reminder_key, scheduled_at FROM notification_deliveries
        WHERE user_id = %s AND status = 'pending' AND scheduled_at > %s
        """,
        (user_id, after),
    ).fetchall()


def cancel(conn: Connection, ids: list[int], reason: str) -> int:
    if not ids:
        return 0
    return conn.execute(
        """
        UPDATE notification_deliveries
        SET status = 'cancelled', last_error = %s, claimed_at = NULL, updated_at = now()
        WHERE id = ANY(%s) AND status IN ('pending', 'processing')
        """,
        (reason, ids),
    ).rowcount


def recover_stuck(conn: Connection, older_than: datetime) -> int:
    """Put rows a crashed worker left in ``processing`` back in the queue.

    The devices that had already accepted are in ``delivered_device_ids``
    only if the worker got as far as recording them; a crash between a push
    service accepting and that record can repeat one reminder on one device.
    """
    return conn.execute(
        """
        UPDATE notification_deliveries
        SET status = 'pending', claimed_at = NULL, next_attempt_at = now(),
            last_error = 'Recovered after the worker stopped mid-delivery', updated_at = now()
        WHERE status = 'processing' AND claimed_at < %s
        """,
        (older_than,),
    ).rowcount


def claim_due(conn: Connection, now: datetime, limit: int) -> list[Delivery]:
    """Atomically take up to ``limit`` due rows for this worker.

    Rows another worker is claiming are skipped, not waited on, and a
    claimed row is ``processing`` from the moment this commits, so no two
    workers ever hold the same reminder.
    """
    rows = conn.execute(
        f"""
        WITH due AS (
            SELECT id FROM notification_deliveries
            WHERE status = 'pending' AND next_attempt_at <= %(now)s
            ORDER BY next_attempt_at, id
            LIMIT %(limit)s
            FOR UPDATE SKIP LOCKED
        )
        UPDATE notification_deliveries d
        SET status = 'processing', claimed_at = %(now)s, attempt_count = d.attempt_count + 1,
            updated_at = now()
        FROM due WHERE d.id = due.id
        RETURNING {", ".join("d." + c.strip() for c in DELIVERY_COLUMNS.split(","))}
        """,
        {"now": now, "limit": limit},
    ).fetchall()
    return [_delivery(row) for row in rows]


def finish(
    conn: Connection,
    delivery_id: int,
    status: str,
    delivered_device_ids: list[int],
    error: str | None = None,
    retry_at: datetime | None = None,
) -> None:
    """Record what an attempt did: ``sent``, ``failed``, ``cancelled``, or
    ``pending`` again with ``retry_at`` for another attempt."""
    conn.execute(
        """
        UPDATE notification_deliveries
        SET status = %(status)s,
            delivered_device_ids = %(delivered)s,
            last_error = %(error)s,
            next_attempt_at = COALESCE(%(retry_at)s, next_attempt_at),
            sent_at = CASE WHEN %(status)s = 'sent' THEN now() ELSE sent_at END,
            claimed_at = NULL,
            updated_at = now()
        WHERE id = %(id)s
        """,
        {"id": delivery_id, "status": status, "delivered": delivered_device_ids,
         "error": (error or None) and error[:1000], "retry_at": retry_at},
    )


def get_delivery(conn: Connection, delivery_id: int) -> Delivery:
    row = conn.execute(
        f"SELECT {DELIVERY_COLUMNS} FROM notification_deliveries WHERE id = %s", (delivery_id,)
    ).fetchone()
    if row is None:
        raise Missing(msg=f"Delivery {delivery_id} not found")
    return _delivery(row)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
