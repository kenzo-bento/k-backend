from sqlite3 import Connection

from model.task import TaskCreate, Task, TaskUpdate
from error import Missing
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from helper.time import resolve_timezone
from data.user import _ensure_column


def create_tables(conn: Connection) -> None:
    # ``source`` is the Google event ID a task was imported from, NULL for
    # tasks created in K. Unlike the ``map`` links it survives a Google
    # disconnect, so a reconnect can find imported tasks again.
    # ``project_id`` links a task to one of the user's projects, NULL if
    # it belongs to none.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            completed INTEGER NOT NULL DEFAULT 0,
            priority INTEGER NOT NULL,
            fixed INTEGER NOT NULL DEFAULT 0,
            category TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            source TEXT,
            project_id INTEGER
        )
    """)
    _ensure_column(conn, "task", "source", "source TEXT")
    _ensure_column(conn, "task", "project_id", "project_id INTEGER")
    conn.execute("""
        CREATE INDEX IF NOT EXISTS task_user_source
        ON task (user_id, source)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS task_user_project
        ON task (user_id, project_id)
    """)


def stored_to_utc(value: datetime) -> datetime:
    """Normalize a timestamp read from storage to timezone-aware UTC.

    Storage is UTC, and every row is written with an explicit offset. A
    stored value without one is data written before that was true and is
    read as UTC.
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
        start_time = stored_to_utc(datetime.fromisoformat(row[3])),
        end_time = stored_to_utc(datetime.fromisoformat(row[4])),
        completed = bool(row[5]),
        priority = row[6],
        fixed = bool(row[7]),
        category = row[8],
        updated_at = stored_to_utc(datetime.fromisoformat(row[9])),
        source = row[10],
        project_id = row[11],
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
    qry = "select 1 from project where id = :id and user_id = :user_id"
    if conn.execute(qry, {"id": project_id, "user_id": user_id}).fetchone() is None:
        raise Missing(msg=f"Project {project_id} not found")

def task_to_dict(task:Task) -> dict:
    return task.model_dump(mode='json')

def get_all(conn: Connection, user_id: int) -> list[Task]:
    qry = "select * from task where user_id = ?"
    rows = conn.execute(qry, (user_id,)).fetchall()
    return [row_to_model(row) for row in rows]

def get_one(conn: Connection, id: int, user_id: int) -> Task:
    qry = "select * from task where id=:id and user_id=:user_id"
    params = {"id" : id, "user_id" : user_id}
    row = conn.execute(qry, params).fetchone()
    if row:
        return row_to_model(row)
    else:
        raise Missing(msg=f"Task {id} not found")

def get_future_tasks(conn: Connection, user_id: int) -> list[Task]:
    """Return all future tasks"""
    now = datetime.now(timezone.utc)
    
    rows = conn.execute(
            "SELECT * FROM task WHERE user_id = ?", (user_id,)
        ).fetchall()
    
    tasks = [
            task
            for task in (row_to_model(row) for row in rows)
            if task.end_time > now
        ]
    
    return sorted(tasks, key = lambda task: task.start_time)

def get_next_week(conn: Connection, user_id: int) -> list[Task]:
    """Return tasks overlapping the window from now to seven days out.

    Filtering is done on parsed datetimes rather than on the stored ISO
    text: rows may contain naive timestamps or different UTC offsets,
    which do not sort chronologically as strings.
    """
    now = datetime.now(timezone.utc)
    end = now + timedelta(days = 7)

    rows = conn.execute(
        "SELECT * FROM task WHERE user_id = ?", (user_id,)
    ).fetchall()

    tasks = [
        task
        for task in (row_to_model(row) for row in rows)
        if task.start_time < end and task.end_time > now
    ]

    return sorted(tasks, key = lambda task: task.start_time)

def get_previous_week(conn: Connection, user_id: int) -> list[Task]:
    """Return tasks overlapping the window from now to seven days ago."""
    now = datetime.now(timezone.utc)
    start = now - timedelta(days = 7)

    rows = conn.execute(
            "SELECT * FROM task WHERE user_id = ?", (user_id,)
        ).fetchall()
    
    tasks = [
            task
            for task in (row_to_model(row) for row in rows)
            if task.start_time < now and task.end_time > start
        ]

    return sorted(tasks, key = lambda task: task.start_time)

def get_by_project(conn: Connection, user_id: int, project_id: int) -> list[Task]:
    """The user's tasks linked to this project, earliest first."""
    qry = "select * from task where user_id = :user_id and project_id = :project_id"
    params = {"user_id": user_id, "project_id": project_id}
    rows = conn.execute(qry, params).fetchall()
    return sorted((row_to_model(row) for row in rows), key = lambda task: task.start_time)

def unlink_project(conn: Connection, user_id: int, project_id: int) -> int:
    """Detach the user's tasks from a project that is being deleted.

    The tasks themselves are kept. Returns how many were detached; the
    caller owns the transaction.
    """
    qry = """
        UPDATE task
        SET project_id = NULL, updated_at = :updated_at
        WHERE user_id = :user_id AND project_id = :project_id
    """
    params = {"user_id": user_id, "project_id": project_id, "updated_at": _updated_at(None)}
    return conn.execute(qry, params).rowcount

def get_by_source(conn: Connection, user_id: int, source: str) -> Task | None:
    """The task imported from this Google event, or None."""
    qry = "select * from task where user_id = :user_id and source = :source"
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
    sync, for a task imported from an event; see ``create_tables``. A
    ``project_id`` must be one of the user's projects, or Missing is raised.
    """
    tz = resolve_timezone(timezone_name)
    task_list = []

    qry = """
        INSERT INTO task
        (user_id, name, start_time, end_time,
         priority, fixed, category, updated_at, source, project_id)
        VALUES (:user_id, :name, :start_time, :end_time,
                :priority, :fixed, :category, :updated_at, :source, :project_id)
    """

    for task in tasks:
        _check_project(conn, task.project_id, user_id)
        params = model_to_dict(task, tz, updated_at)
        params["user_id"] = user_id
        params["source"] = source

        curs = conn.execute(qry, params)

        task_list.append(
            Task(id=curs.lastrowid, **params)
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

    fields = ", ".join(f"{key}=:{key}" for key in params)

    qry = f"""
        UPDATE task
        SET {fields}
        WHERE id=:id AND user_id=:user_id
    """

    params["id"] = id
    params["user_id"] = user_id

    curs = conn.execute(qry, params)

    if curs.rowcount == 1:
        return get_one(conn, id, user_id)

    raise Missing(msg=f"Task {id} not found")

def delete(conn: Connection, id: int, user_id: int) -> bool:
    qry = "delete from task where id = :id and user_id = :user_id"
    params = {"id": id, "user_id" : user_id}
    curs = conn.execute(qry, params)
    if curs.rowcount != 1:
        raise Missing(msg = f"Task {id} not found")
    return True

def count_tasks(conn: Connection, user_id: int) -> int:
    qry = """
        SELECT COUNT(*)
        FROM task
        WHERE user_id = ?
    """
    return conn.execute(qry, (user_id,)).fetchone()[0]
