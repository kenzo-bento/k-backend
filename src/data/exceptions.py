"""Exceptions to recurring tasks: how one occurrence differs from its rule.

The schema lives in backend/migrations (0004_recurring_exceptions.sql). An
occurrence is identified by (recurring_task_id, occurrence_date) and has at
most one exception. Ownership goes through the recurring task, so every
query here joins it on user_id.
"""

from datetime import date, datetime, timezone

from data import Connection
from data.task import stored_to_utc
from error import Missing
from model.task import ExceptionKind, RecurringException


def _row_to_model(row: tuple) -> RecurringException:
    return RecurringException(
        recurring_task_id=row[0],
        occurrence_date=row[1],
        kind=row[2],
        new_start_time=stored_to_utc(row[3]) if row[3] else None,
        new_end_time=stored_to_utc(row[4]) if row[4] else None,
    )


COLUMNS = "e.recurring_task_id, e.occurrence_date, e.kind, e.new_start_time, e.new_end_time"


def get_in_range(
    conn: Connection,
    user_id: int,
    first: date,
    last: date,
    start: datetime,
    end: datetime,
) -> list[RecurringException]:
    """The user's exceptions that can affect ``start``..``end``: those for
    dates ``first``..``last``, and those whose new times overlap the range
    (an occurrence moved in from another date)."""
    qry = f"""
        SELECT {COLUMNS} FROM recurring_exception e
        JOIN recurring_task r ON r.id = e.recurring_task_id
        WHERE r.user_id = %(user_id)s
          AND (e.occurrence_date BETWEEN %(first)s AND %(last)s
               OR (e.new_start_time < %(end)s AND e.new_end_time > %(start)s))
        ORDER BY e.recurring_task_id, e.occurrence_date
    """
    params = {"user_id": user_id, "first": first, "last": last, "start": start, "end": end}
    return [_row_to_model(row) for row in conn.execute(qry, params).fetchall()]


def get_for_rule(conn: Connection, user_id: int, recurring_task_id: int) -> list[RecurringException]:
    """Every exception of one recurring task, earliest first."""
    qry = f"""
        SELECT {COLUMNS} FROM recurring_exception e
        JOIN recurring_task r ON r.id = e.recurring_task_id
        WHERE r.user_id = %(user_id)s AND e.recurring_task_id = %(id)s
        ORDER BY e.occurrence_date
    """
    rows = conn.execute(qry, {"user_id": user_id, "id": recurring_task_id}).fetchall()
    return [_row_to_model(row) for row in rows]


def get_one(conn: Connection, user_id: int, recurring_task_id: int, occurrence_date: date) -> RecurringException | None:
    qry = f"""
        SELECT {COLUMNS} FROM recurring_exception e
        JOIN recurring_task r ON r.id = e.recurring_task_id
        WHERE r.user_id = %(user_id)s AND e.recurring_task_id = %(id)s
          AND e.occurrence_date = %(day)s
    """
    row = conn.execute(qry, {"user_id": user_id, "id": recurring_task_id, "day": occurrence_date}).fetchone()
    return _row_to_model(row) if row else None


def upsert(
    conn: Connection,
    user_id: int,
    recurring_task_id: int,
    occurrence_date: date,
    kind: ExceptionKind,
    new_start_time: datetime | None = None,
    new_end_time: datetime | None = None,
) -> RecurringException:
    """Set the occurrence's exception, replacing any it had; the caller owns
    the transaction. Raises Missing unless the recurring task is the user's."""
    owned = conn.execute(
        "SELECT 1 FROM recurring_task WHERE id = %s AND user_id = %s", (recurring_task_id, user_id)
    ).fetchone()
    if owned is None:
        raise Missing(msg=f"Recurring task {recurring_task_id} not found")

    now = datetime.now(timezone.utc)
    qry = """
        INSERT INTO recurring_exception
            (recurring_task_id, occurrence_date, kind, new_start_time, new_end_time, created_at, updated_at)
        VALUES (%(id)s, %(day)s, %(kind)s, %(start)s, %(end)s, %(now)s, %(now)s)
        ON CONFLICT (recurring_task_id, occurrence_date) DO UPDATE SET
            kind = excluded.kind,
            new_start_time = excluded.new_start_time,
            new_end_time = excluded.new_end_time,
            updated_at = excluded.updated_at
        RETURNING recurring_task_id, occurrence_date, kind, new_start_time, new_end_time
    """
    params = {"id": recurring_task_id, "day": occurrence_date, "kind": kind,
              "start": new_start_time, "end": new_end_time, "now": now}
    return _row_to_model(conn.execute(qry, params).fetchone())


def delete(conn: Connection, user_id: int, recurring_task_id: int, occurrence_date: date) -> bool:
    """Remove the occurrence's exception, if any; True if one was removed."""
    qry = """
        DELETE FROM recurring_exception e
        USING recurring_task r
        WHERE r.id = e.recurring_task_id AND r.user_id = %(user_id)s
          AND e.recurring_task_id = %(id)s AND e.occurrence_date = %(day)s
    """
    curs = conn.execute(qry, {"user_id": user_id, "id": recurring_task_id, "day": occurrence_date})
    return curs.rowcount == 1


def move_to_rule(
    conn: Connection,
    from_id: int,
    to_id: int,
    dates: list[date],
) -> None:
    """Re-attach the exceptions for ``dates`` from one rule to another (a
    series split); the caller owns the transaction and checks ownership."""
    if not dates:
        return
    conn.execute(
        """
        UPDATE recurring_exception SET recurring_task_id = %(to)s, updated_at = now()
        WHERE recurring_task_id = %(from)s AND occurrence_date = ANY(%(dates)s)
        """,
        {"from": from_id, "to": to_id, "dates": dates},
    )


def delete_from(conn: Connection, recurring_task_id: int, first: date) -> None:
    """Remove the rule's exceptions on or after ``first``; the caller owns
    the transaction and checks ownership."""
    conn.execute(
        "DELETE FROM recurring_exception WHERE recurring_task_id = %s AND occurrence_date >= %s",
        (recurring_task_id, first),
    )
