from datetime import date, datetime, timezone

from data import Connection
from error import Missing
from model.task import RecurringTask, RecurringTaskCreate, RecurringTaskUpdate


# The schema lives in backend/migrations (0002_recurring_task.sql). A
# recurring task repeats weekly on ``day_of_week`` (0 = Monday) between
# ``start_date`` and ``end_date``; its times are wall-clock times in its own
# ``timezone``, so they are stored as-is, not converted to UTC. The model
# has no user_id, so it lives only in the table.
#
# The rule is the only record of its occurrences: none are stored. How one
# occurrence differs from the rule lives in data.exceptions, and
# service.recurring.expand combines the two.

# Selected by name, so the row layout doesn't depend on column order.
COLUMNS = (
    "id, title, day_of_week, start_time, end_time, fixed,"
    " start_date, end_date, category, timezone,"
    " reminder_enabled, reminder_minutes_before"
)


def row_to_model(row: tuple) -> RecurringTask:
    return RecurringTask(
        id = row[0],
        title = row[1],
        day_of_week = row[2],
        start_time = row[3],
        end_time = row[4],
        fixed = row[5],
        start_date = row[6],
        end_date = row[7],
        category = row[8],
        timezone = row[9],
        reminder_enabled = row[10],
        reminder_minutes_before = row[11],
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_all(conn: Connection, user_id: int) -> list[RecurringTask]:
    """The user's recurring tasks, ended ones included, in week order."""
    qry = f"""
        select {COLUMNS} from recurring_task
        where user_id = %s
        order by day_of_week, start_time, id
    """
    rows = conn.execute(qry, (user_id,)).fetchall()
    return [row_to_model(row) for row in rows]


def get_active(conn: Connection, user_id: int, on: date) -> list[RecurringTask]:
    """The user's recurring tasks that haven't ended before ``on``."""
    qry = f"""
        select {COLUMNS} from recurring_task
        where user_id = %(user_id)s and (end_date is null or end_date >= %(on)s)
        order by day_of_week, start_time, id
    """
    rows = conn.execute(qry, {"user_id": user_id, "on": on}).fetchall()
    return [row_to_model(row) for row in rows]


def get_in_range(conn: Connection, user_id: int, first: date, last: date) -> list[RecurringTask]:
    """The user's recurring tasks whose dates overlap ``first``..``last``.

    A day of slack on each side covers zones away from UTC and occurrences
    that run past midnight; expansion trims to the exact range.
    """
    qry = f"""
        select {COLUMNS} from recurring_task
        where user_id = %(user_id)s
          and start_date <= %(last)s::date + 1
          and (end_date is null or end_date >= %(first)s::date - 1)
        order by day_of_week, start_time, id
    """
    rows = conn.execute(qry, {"user_id": user_id, "first": first, "last": last}).fetchall()
    return [row_to_model(row) for row in rows]


def get_one(conn: Connection, id: int, user_id: int) -> RecurringTask:
    qry = f"select {COLUMNS} from recurring_task where id=%(id)s and user_id=%(user_id)s"
    row = conn.execute(qry, {"id": id, "user_id": user_id}).fetchone()
    if row:
        return row_to_model(row)
    raise Missing(msg = f"Recurring task {id} not found")


def get_owner(conn: Connection, id: int) -> int | None:
    """The user a recurring task belongs to, or None if it doesn't exist."""
    row = conn.execute("select user_id from recurring_task where id = %s", (id,)).fetchone()
    return row[0] if row else None


def create(
    conn: Connection,
    tasks: list[RecurringTaskCreate],
    user_id: int,
) -> list[RecurringTask]:
    """Insert every recurring task in the batch; the caller owns the transaction."""
    qry = f"""
        INSERT INTO recurring_task
        (user_id, title, day_of_week, start_time, end_time, fixed,
         start_date, end_date, category, timezone, created_at, updated_at,
         reminder_enabled, reminder_minutes_before)
        VALUES (%(user_id)s, %(title)s, %(day_of_week)s, %(start_time)s, %(end_time)s,
                %(fixed)s, %(start_date)s, %(end_date)s, %(category)s, %(timezone)s,
                %(created_at)s, %(updated_at)s,
                %(reminder_enabled)s, %(reminder_minutes_before)s)
        RETURNING {COLUMNS}
    """

    created = []
    for task in tasks:
        now = _now()
        params = task.model_dump()
        params.update(user_id = user_id, created_at = now, updated_at = now)
        created.append(row_to_model(conn.execute(qry, params).fetchone()))

    return created


def modify(
    conn: Connection,
    id: int,
    task: RecurringTaskUpdate,
    user_id: int,
) -> RecurringTask:
    """Update the fields the caller set; the caller owns the transaction.

    Nulls are ignored, except an explicit ``end_date=None``, which makes the
    task repeat indefinitely.
    """
    params = task.model_dump(exclude_unset = True, exclude_none = True)
    if "end_date" in task.model_fields_set:
        params["end_date"] = task.end_date

    if not params:
        raise ValueError("No fields provided to update")

    params["updated_at"] = _now()
    fields = ", ".join(f"{key}=%({key})s" for key in params)

    qry = f"""
        UPDATE recurring_task
        SET {fields}
        WHERE id=%(id)s AND user_id=%(user_id)s
        RETURNING {COLUMNS}
    """
    params["id"] = id
    params["user_id"] = user_id

    row = conn.execute(qry, params).fetchone()
    if row:
        return row_to_model(row)
    raise Missing(msg = f"Recurring task {id} not found")


def delete(conn: Connection, id: int, user_id: int) -> bool:
    """Delete a recurring task and, by cascade, its exceptions."""
    qry = "delete from recurring_task where id=%(id)s and user_id=%(user_id)s"
    curs = conn.execute(qry, {"id": id, "user_id": user_id})
    if curs.rowcount != 1:
        raise Missing(msg = f"Recurring task {id} not found")
    return True
