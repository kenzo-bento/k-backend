from sqlite3 import Connection

from model.task import TaskCreate, Task, TaskUpdate
from error import Missing
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from helper.time import resolve_timezone


def create_tables(conn: Connection) -> None:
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
            category TEXT NOT NULL
        )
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
        category = row[8]
    )

def model_to_dict(task: TaskCreate, tz: ZoneInfo) -> dict:
    data = task.model_dump(mode="json")
    data["start_time"] = request_to_utc(task.start_time, tz).isoformat()
    data["end_time"] = request_to_utc(task.end_time, tz).isoformat()
    data["completed"] = False
    return data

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

def create(
    conn: Connection,
    tasks: list[TaskCreate],
    user_id: int,
    timezone_name: str | None = None,
) -> list[Task]:
    """Insert every task in the batch; the caller owns the transaction.

    ``timezone_name`` is the user's timezone, used to resolve any timestamp
    they left without an offset. See ``request_to_utc``.
    """
    tz = resolve_timezone(timezone_name)
    task_list = []

    qry = """
        INSERT INTO task
        (user_id, name, start_time, end_time,
         priority, fixed, category)
        VALUES (:user_id, :name, :start_time, :end_time,
                :priority, :fixed, :category)
    """

    for task in tasks:
        params = model_to_dict(task, tz)
        params["user_id"] = user_id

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
) -> Task:
    # ``InternalTaskUpdate`` carries the target id; it belongs in the WHERE
    # clause only, never in the SET clause.
    params = task.model_dump(exclude_unset=True, exclude={"id"})
    tz = resolve_timezone(timezone_name)

    for field in ("start_time", "end_time"):
        if params.get(field) is not None:
            params[field] = request_to_utc(params[field], tz).isoformat()

    if not params:
        raise ValueError("No fields provided to update")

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
