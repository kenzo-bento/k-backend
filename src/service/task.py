from sqlite3 import Connection

from model.task import Task, TaskUpdate
import data.task as data

def get_all(conn: Connection, user_id: int) -> list[Task]:
    return data.get_all(conn, user_id)

def get_one(conn: Connection, id: int, user_id: int) -> Task:
    return data.get_one(conn, id, user_id)

def get_next_week(conn: Connection, user_id: int) -> list[Task]:
    return data.get_next_week(conn, user_id)

def modify(
    conn: Connection,
    id: int,
    task: TaskUpdate,
    user_id: int,
    timezone: str | None = None,
) -> Task:
    """Update a task, reading any offset-less time as the user's local time."""
    with conn:
        return data.modify(conn, id, task, user_id, timezone)

def delete(conn: Connection, id: int, user_id: int) -> None:
    with conn:
        return data.delete(conn, id, user_id)
