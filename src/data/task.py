from sqlite3 import Connection

from model.task import TaskCreate, Task, TaskUpdate
from error import Missing
from datetime import datetime, timedelta, timezone


def create_tables(conn: Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            details TEXT,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL
        )
    """)


def to_utc(value: datetime) -> datetime:
    """Normalize a stored timestamp to timezone-aware UTC.

    Timestamps written without an offset are assumed to be UTC.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo = timezone.utc)
    return value.astimezone(timezone.utc)

def row_to_model(row: tuple) -> Task:
    return Task(
        id = row[0],
        name = row[2],
        details = row[3],
        start_time = to_utc(datetime.fromisoformat(row[4])),
        end_time = to_utc(datetime.fromisoformat(row[5])),
    )

def model_to_dict(task: TaskCreate) -> dict:
    data = task.model_dump(mode="json")
    data["start_time"] = to_utc(task.start_time).isoformat()
    data["end_time"] = to_utc(task.end_time).isoformat()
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
) -> list[Task]:
    """Insert every task in the batch; the caller owns the transaction."""
    task_list = []

    qry = """
        INSERT INTO task
        (user_id, name, details, start_time, end_time)
        VALUES (:user_id, :name, :details, :start_time, :end_time)
    """

    for task in tasks:
        params = model_to_dict(task)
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
) -> Task:
    params = task.model_dump(exclude_unset=True)

    for field in ("start_time", "end_time"):
        if params.get(field) is not None:
            params[field] = to_utc(params[field]).isoformat()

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
