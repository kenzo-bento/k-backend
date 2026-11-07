"""All-day tasks in the database. The caller owns every transaction.

The schema lives in backend/migrations/0007_all_day_tasks.sql. Dates are
the user's local calendar dates and are stored as-is. Deleting archives
the row in ``xall_day_task``, as ``xtasks`` does for tasks.
"""

from datetime import date, datetime, timezone

from data import Connection
from data.task import _check_project, stored_to_utc
from error import Missing
from model.all_day import AllDayTask, AllDayTaskCreate, AllDayTaskUpdate

# Selected by name, so the row layout doesn't depend on column order.
COLUMNS = (
    "id, name, start_date, end_date, completed, priority, fixed, category,"
    " project_id, source, reminder_enabled, reminder_time, updated_at"
)


def row_to_model(row: tuple) -> AllDayTask:
    return AllDayTask(
        id=row[0],
        name=row[1],
        start_date=row[2],
        end_date=row[3],
        completed=row[4],
        priority=row[5],
        fixed=row[6],
        category=row[7],
        project_id=row[8],
        source=row[9],
        reminder_enabled=row[10],
        reminder_time=row[11],
        updated_at=stored_to_utc(row[12]),
    )


def _now(value: datetime | None = None) -> str:
    return stored_to_utc(value or datetime.now(timezone.utc)).isoformat()


def get_all(conn: Connection, user_id: int) -> list[AllDayTask]:
    qry = f"select {COLUMNS} from all_day_task where user_id = %s order by start_date, end_date, id"
    return [row_to_model(row) for row in conn.execute(qry, (user_id,)).fetchall()]


def get_one(conn: Connection, id: int, user_id: int) -> AllDayTask:
    qry = f"select {COLUMNS} from all_day_task where id = %(id)s and user_id = %(user_id)s"
    row = conn.execute(qry, {"id": id, "user_id": user_id}).fetchone()
    if row:
        return row_to_model(row)
    raise Missing(msg=f"All-day task {id} not found")


def get_range(conn: Connection, user_id: int, first: date, last: date) -> list[AllDayTask]:
    """The user's all-day tasks covering any day in ``first``..``last``
    (both inclusive), earliest first."""
    qry = f"""
        select {COLUMNS} from all_day_task
        where user_id = %(user_id)s and start_date <= %(last)s and end_date >= %(first)s
        order by start_date, end_date, id
    """
    rows = conn.execute(qry, {"user_id": user_id, "first": first, "last": last}).fetchall()
    return [row_to_model(row) for row in rows]


def get_reminder_candidates(conn: Connection, user_id: int, first: date, last: date) -> list[AllDayTask]:
    """Unfinished all-day tasks with reminders on that start in ``first``..``last``."""
    qry = f"""
        select {COLUMNS} from all_day_task
        where user_id = %(user_id)s and not completed and reminder_enabled
          and start_date between %(first)s and %(last)s
        order by start_date, id
    """
    rows = conn.execute(qry, {"user_id": user_id, "first": first, "last": last}).fetchall()
    return [row_to_model(row) for row in rows]


def create(
    conn: Connection,
    tasks: list[AllDayTaskCreate],
    user_id: int,
    updated_at: datetime | None = None,
    source: str | None = None,
) -> list[AllDayTask]:
    """Insert every all-day task in the batch. A ``project_id`` must be one
    of the user's projects, or Missing is raised."""
    qry = f"""
        INSERT INTO all_day_task
        (user_id, name, start_date, end_date, completed, priority, fixed, category,
         project_id, source, reminder_enabled, reminder_time, created_at, updated_at)
        VALUES (%(user_id)s, %(name)s, %(start_date)s, %(end_date)s, false, %(priority)s,
                %(fixed)s, %(category)s, %(project_id)s, %(source)s, %(reminder_enabled)s,
                %(reminder_time)s, %(created_at)s, %(updated_at)s)
        RETURNING {COLUMNS}
    """
    created = []
    for task in tasks:
        _check_project(conn, task.project_id, user_id)
        params = task.model_dump()
        params.update(user_id=user_id, source=source, created_at=_now(), updated_at=_now(updated_at))
        created.append(row_to_model(conn.execute(qry, params).fetchone()))
    return created


def modify(
    conn: Connection,
    id: int,
    task: AllDayTaskUpdate,
    user_id: int,
    updated_at: datetime | None = None,
) -> AllDayTask:
    """Update the fields the caller set. Nulls are ignored, except an
    explicit ``project_id=None``, which unlinks the project.

    The dates are checked against the stored ones, so moving only the start
    past the end raises ValueError.
    """
    current = get_one(conn, id, user_id)

    params = task.model_dump(exclude_unset=True, exclude_none=True)
    if "project_id" in task.model_fields_set:
        _check_project(conn, task.project_id, user_id)
        params["project_id"] = task.project_id
    if not params:
        raise ValueError("No fields provided to update")

    start = params.get("start_date", current.start_date)
    end = params.get("end_date", current.end_date)
    if end < start:
        raise ValueError("end_date must be on or after start_date")

    params["updated_at"] = _now(updated_at)
    fields = ", ".join(f"{key} = %({key})s" for key in params)
    qry = f"""
        UPDATE all_day_task SET {fields}
        WHERE id = %(id)s AND user_id = %(user_id)s
        RETURNING {COLUMNS}
    """
    params.update(id=id, user_id=user_id)
    return row_to_model(conn.execute(qry, params).fetchone())


def archive(conn: Connection, id: int, user_id: int, google_event_id: str | None = None) -> AllDayTask:
    """Delete an all-day task, recording it in ``xall_day_task``. Returns
    the task as it was."""
    task = get_one(conn, id, user_id)
    conn.execute(
        """
        INSERT INTO xall_day_task
            (id, user_id, name, start_date, end_date, completed, priority, fixed,
             category, google_event_id, deleted_at)
        VALUES (%(id)s, %(user_id)s, %(name)s, %(start_date)s, %(end_date)s, %(completed)s,
                %(priority)s, %(fixed)s, %(category)s, %(google_event_id)s, %(deleted_at)s)
        ON CONFLICT (id) DO NOTHING
        """,
        {**task.model_dump(include={"id", "name", "start_date", "end_date", "completed",
                                    "priority", "fixed", "category"}),
         "user_id": user_id, "google_event_id": google_event_id or task.source, "deleted_at": _now()},
    )
    conn.execute("DELETE FROM all_day_task WHERE id = %(id)s AND user_id = %(user_id)s",
                 {"id": id, "user_id": user_id})
    return task


def get_by_source(conn: Connection, user_id: int, source: str) -> AllDayTask | None:
    """The all-day task imported from this Google event, or None."""
    qry = f"select {COLUMNS} from all_day_task where user_id = %(user_id)s and source = %(source)s"
    row = conn.execute(qry, {"user_id": user_id, "source": source}).fetchone()
    return row_to_model(row) if row else None


def delete(conn: Connection, id: int, user_id: int) -> None:
    """Delete without archiving, for an item that lives on as a timed task
    (Google sync turned its event into a timed one). Use ``archive`` for a
    deletion."""
    curs = conn.execute("DELETE FROM all_day_task WHERE id = %(id)s AND user_id = %(user_id)s",
                        {"id": id, "user_id": user_id})
    if curs.rowcount != 1:
        raise Missing(msg=f"All-day task {id} not found")
