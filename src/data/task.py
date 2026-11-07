from data import Connection

from model.task import TaskCreate, Task, TaskUpdate
from error import Missing
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from helper.time import resolve_timezone


# The schema lives in backend/migrations. ``source`` is the Google event ID a
# task was imported from, NULL for tasks created in K. Unlike the ``map``
# links it survives a Google disconnect, so a reconnect can find imported
# tasks again. ``project_id`` links a task to one of the user's projects,
# NULL if it belongs to none.


def stored_to_utc(value: datetime) -> datetime:
    """Normalize a timestamp read from storage to timezone-aware UTC.

    Times are stored as ``timestamptz``, which comes back aware in the
    session's timezone. A naive value is read as UTC.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo = timezone.utc)
    return value.astimezone(timezone.utc)


def request_to_utc(value: datetime, tz: ZoneInfo) -> datetime:
    """Interpret an incoming timestamp as an instant in UTC.

    This is the other half of ``stored_to_utc`` and the two are not
    interchangeable. A request timestamp without an offset is the user's
    local wall clock -- ``23:00`` means 11 pm where they are, not 11 pm UTC --
    so it is resolved in ``tz`` before being stored. A timestamp carrying an
    offset is already an instant and is only converted.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo = tz).astimezone(timezone.utc)
    return value.astimezone(timezone.utc)

def row_to_model(row: tuple) -> Task:
    return Task(
        id = row[0],
        name = row[2],
        start_time = stored_to_utc(row[3]),
        end_time = stored_to_utc(row[4]),
        completed = row[5],
        priority = row[6],
        fixed = row[7],
        category = row[8],
        updated_at = stored_to_utc(row[9]),
        source = row[10],
        project_id = row[11],
        reminder_enabled = row[12],
        reminder_minutes_before = row[13],
    )

def model_to_dict(
    task: TaskCreate,
    tz: ZoneInfo,
    updated_at: datetime | None = None,
) -> dict:
    data = task.model_dump(mode="json")
    data["start_time"] = request_to_utc(task.start_time, tz).isoformat()
    data["end_time"] = request_to_utc(task.end_time, tz).isoformat()
    data["completed"] = False
    data["updated_at"] = _updated_at(updated_at)
    return data

def _updated_at(value: datetime | None) -> str:
    """``updated_at`` as stored: the given instant, or now, in UTC.

    Google sync passes the event's own ``updated`` time so a change it has
    just applied does not look newer than Google on the next sync.
    """
    if value is None:
        value = datetime.now(timezone.utc)
    return stored_to_utc(value).isoformat()

def _check_project(conn: Connection, project_id: int | None, user_id: int) -> None:
    """Raise Missing unless ``project_id`` is None or one of the user's
    projects, so a task can't be linked to someone else's project."""
    if project_id is None:
        return
    qry = "select 1 from project where id = %(id)s and user_id = %(user_id)s"
    if conn.execute(qry, {"id": project_id, "user_id": user_id}).fetchone() is None:
        raise Missing(msg=f"Project {project_id} not found")

def task_to_dict(task:Task) -> dict:
    return task.model_dump(mode='json')

def get_all(conn: Connection, user_id: int) -> list[Task]:
    qry = "select * from task where user_id = %s"
    rows = conn.execute(qry, (user_id,)).fetchall()
    return [row_to_model(row) for row in rows]

def get_one(conn: Connection, id: int, user_id: int) -> Task:
    qry = "select * from task where id=%(id)s and user_id=%(user_id)s"
    params = {"id" : id, "user_id" : user_id}
    row = conn.execute(qry, params).fetchone()
    if row:
        return row_to_model(row)
    else:
        raise Missing(msg=f"Task {id} not found")

def _overlapping(
    conn: Connection,
    user_id: int,
    start: datetime | None,
    end: datetime | None,
) -> list[Task]:
    """The user's tasks overlapping ``start``..``end``, earliest first.

    A None bound leaves that side open.
    """
    qry = """
        SELECT * FROM task
        WHERE user_id = %(user_id)s
          AND (%(end)s::timestamptz IS NULL OR start_time < %(end)s)
          AND (%(start)s::timestamptz IS NULL OR end_time > %(start)s)
        ORDER BY start_time, id
    """
    params = {"user_id": user_id, "start": start, "end": end}
    rows = conn.execute(qry, params).fetchall()
    return [row_to_model(row) for row in rows]

def get_overlapping(conn: Connection, user_id: int, start: datetime, end: datetime) -> list[Task]:
    """The user's tasks overlapping ``start``..``end``, earliest first."""
    return _overlapping(conn, user_id, start, end)

def get_future_tasks(conn: Connection, user_id: int) -> list[Task]:
    """Return all tasks that have not ended yet, earliest first."""
    return _overlapping(conn, user_id, datetime.now(timezone.utc), None)

def get_next_week(conn: Connection, user_id: int) -> list[Task]:
    """Return tasks overlapping the window from now to seven days out."""
    now = datetime.now(timezone.utc)
    return _overlapping(conn, user_id, now, now + timedelta(days = 7))

def get_previous_week(conn: Connection, user_id: int) -> list[Task]:
    """Return tasks overlapping the window from now to seven days ago."""
    now = datetime.now(timezone.utc)
    return _overlapping(conn, user_id, now - timedelta(days = 7), now)

def get_reminder_candidates(
    conn: Connection,
    user_id: int,
    start_after: datetime,
    start_until: datetime,
) -> list[Task]:
    """Unfinished tasks with reminders on, starting in ``start_after``..``start_until``."""
    qry = """
        SELECT * FROM task
        WHERE user_id = %(user_id)s AND NOT completed AND reminder_enabled
          AND start_time > %(after)s AND start_time <= %(until)s
        ORDER BY start_time, id
    """
    params = {"user_id": user_id, "after": start_after, "until": start_until}
    return [row_to_model(row) for row in conn.execute(qry, params).fetchall()]

def get_by_project(conn: Connection, user_id: int, project_id: int) -> list[Task]:
    """The user's tasks linked to this project, earliest first."""
    qry = """
        select * from task
        where user_id = %(user_id)s and project_id = %(project_id)s
        order by start_time, id
    """
    params = {"user_id": user_id, "project_id": project_id}
    rows = conn.execute(qry, params).fetchall()
    return [row_to_model(row) for row in rows]

def unlink_project(conn: Connection, user_id: int, project_id: int) -> int:
    """Detach the user's tasks from a project that is being deleted.

    The tasks themselves are kept. Returns how many were detached; the
    caller owns the transaction.
    """
    qry = """
        UPDATE task
        SET project_id = NULL, updated_at = %(updated_at)s
        WHERE user_id = %(user_id)s AND project_id = %(project_id)s
    """
    params = {"user_id": user_id, "project_id": project_id, "updated_at": _updated_at(None)}
    return conn.execute(qry, params).rowcount

def get_by_source(conn: Connection, user_id: int, source: str) -> Task | None:
    """The task imported from this Google event, or None."""
    qry = "select * from task where user_id = %(user_id)s and source = %(source)s"
    params = {"user_id": user_id, "source": source}
    row = conn.execute(qry, params).fetchone()
    return row_to_model(row) if row else None

def create(
    conn: Connection,
    tasks: list[TaskCreate],
    user_id: int,
    timezone_name: str | None = None,
    updated_at: datetime | None = None,
    source: str | None = None,
) -> list[Task]:
    """Insert every task in the batch; the caller owns the transaction.

    ``timezone_name`` is the user's timezone, used to resolve any timestamp
    they left without an offset. See ``request_to_utc``. ``updated_at``
    defaults to now; see ``_updated_at``. ``source`` is set only by Google
    sync, for a task imported from an event. A ``project_id`` must be one
    of the user's projects, or Missing is raised.
    """
    tz = resolve_timezone(timezone_name)
    task_list = []

    qry = """
        INSERT INTO task
        (user_id, name, start_time, end_time, completed,
         priority, fixed, category, updated_at, source, project_id,
         reminder_enabled, reminder_minutes_before)
        VALUES (%(user_id)s, %(name)s, %(start_time)s, %(end_time)s, %(completed)s,
                %(priority)s, %(fixed)s, %(category)s, %(updated_at)s, %(source)s,
                %(project_id)s, %(reminder_enabled)s, %(reminder_minutes_before)s)
        RETURNING id
    """

    for task in tasks:
        _check_project(conn, task.project_id, user_id)
        params = model_to_dict(task, tz, updated_at)
        params["user_id"] = user_id
        params["source"] = source

        curs = conn.execute(qry, params)

        task_list.append(
            Task(id=curs.fetchone()[0], **params)
        )

    return task_list

def modify(
    conn: Connection,
    id: int,
    task: TaskUpdate,
    user_id: int,
    timezone_name: str | None = None,
    updated_at: datetime | None = None,
) -> Task:
    """Update the fields the caller set; the caller owns the transaction."""
    # ``InternalTaskUpdate`` carries the target id; it belongs in the WHERE
    # clause only, never in the SET clause.
    params = task.model_dump(exclude_unset=True, exclude={"id"}, exclude_none = True)
    tz = resolve_timezone(timezone_name)

    for field in ("start_time", "end_time"):
        if params.get(field) is not None:
            params[field] = request_to_utc(params[field], tz).isoformat()

    # Nulls are dropped above, but an explicit null project_id is how a
    # task is detached from its project, so it is kept.
    if "project_id" in task.model_fields_set:
        _check_project(conn, task.project_id, user_id)
        params["project_id"] = task.project_id

    if not params:
        raise ValueError("No fields provided to update")

    # Every write moves updated_at; Google sync reconciles on it.
    params["updated_at"] = _updated_at(updated_at)

    fields = ", ".join(f"{key}=%({key})s" for key in params)

    qry = f"""
        UPDATE task
        SET {fields}
        WHERE id=%(id)s AND user_id=%(user_id)s
    """

    params["id"] = id
    params["user_id"] = user_id

    curs = conn.execute(qry, params)

    if curs.rowcount == 1:
        return get_one(conn, id, user_id)

    raise Missing(msg=f"Task {id} not found")

def delete(conn: Connection, id: int, user_id: int) -> bool:
    qry = "delete from task where id = %(id)s and user_id = %(user_id)s"
    params = {"id": id, "user_id" : user_id}
    curs = conn.execute(qry, params)
    if curs.rowcount != 1:
        raise Missing(msg = f"Task {id} not found")
    return True

def count_tasks(conn: Connection, user_id: int) -> int:
    qry = """
        SELECT COUNT(*)
        FROM task
        WHERE user_id = %s
    """
    return conn.execute(qry, (user_id,)).fetchone()[0]

def get_unlinked_upcoming(conn: Connection, user_id: int, now: datetime) -> list[Task]:
    """The user's tasks made in K. (no Google source) that haven't ended
    and have no Google event yet, earliest first."""
    qry = """
        SELECT t.* FROM task t
        WHERE t.user_id = %(user_id)s AND t.end_time > %(now)s AND t.source IS NULL
          AND NOT EXISTS (SELECT 1 FROM map m WHERE m.user_id = t.user_id AND m.task_id = t.id)
        ORDER BY t.start_time, t.id
    """
    rows = conn.execute(qry, {"user_id": user_id, "now": now}).fetchall()
    return [row_to_model(row) for row in rows]
