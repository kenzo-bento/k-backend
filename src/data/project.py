from datetime import datetime, timezone
from sqlite3 import Connection

from model.project import Project, ProjectCreate, ProjectUpdate
from error import Missing

from helper.time import resolve_timezone
from data.task import request_to_utc, stored_to_utc


REQUIRED = ("name", "priority", "is_active")

def create_tables(conn: Connection) -> None:
    # Projects belong to a user like tasks do; the model has no user_id, so
    # it lives only in the table and every query is scoped by it.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS project (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            description TEXT,
            deadline TEXT,
            priority INTEGER NOT NULL DEFAULT 3,
            estimated_total_hours REAL,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS project_user
        ON project (user_id)
    """)


def _read_time(value: str | None) -> datetime | None:
    return stored_to_utc(datetime.fromisoformat(value)) if value else None


def row_to_model(row: tuple) -> Project:
    return Project(
        id = row[0],
        name = row[2],
        description = row[3],
        deadline = _read_time(row[4]),
        priority = row[5],
        estimated_total_hours = row[6],
        is_active = bool(row[7]),
        created_at = _read_time(row[8]),
        updated_at = _read_time(row[9]),
    )


def model_to_dict(
    project: ProjectCreate | ProjectUpdate,
    timezone_name: str | None = None,
    exclude_unset: bool = False,
) -> dict:
    """Flatten a project payload into column values.

    Updates pass ``exclude_unset`` so only the fields the caller sent are
    written. A null for a NOT NULL column is dropped rather than written,
    while description, deadline and hours can be cleared. An offset-less
    deadline is the user's wall clock; see ``request_to_utc``.
    """
    data = project.model_dump(exclude_unset = exclude_unset)

    for field in REQUIRED:
        if field in data and data[field] is None:
            del data[field]

    if data.get("deadline") is not None:
        tz = resolve_timezone(timezone_name)
        data["deadline"] = request_to_utc(data["deadline"], tz).isoformat()

    if "is_active" in data:
        data["is_active"] = int(data["is_active"])

    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    return data


def get_all(conn: Connection, user_id: int) -> list[Project]:
    qry = "select * from project where user_id = ?"
    rows = conn.execute(qry, (user_id,)).fetchall()
    return [row_to_model(row) for row in rows]


def get_one(conn: Connection, id: int, user_id: int) -> Project:
    qry = "select * from project where id=:id and user_id=:user_id"
    row = conn.execute(qry, {"id": id, "user_id": user_id}).fetchone()
    if row:
        return row_to_model(row)
    raise Missing(msg = f"Project {id} not found")


def create(
    conn: Connection,
    project: ProjectCreate,
    user_id: int,
    timezone_name: str | None = None,
) -> Project:
    """Insert the user's project; the caller owns the transaction."""
    params = model_to_dict(project, timezone_name)
    params["user_id"] = user_id
    params["created_at"] = params["updated_at"]

    qry = """
        INSERT INTO project
        (user_id, name, description, deadline, priority,
         estimated_total_hours, is_active, created_at, updated_at)
        VALUES (:user_id, :name, :description, :deadline, :priority,
                :estimated_total_hours, :is_active, :created_at, :updated_at)
    """

    curs = conn.execute(qry, params)
    return get_one(conn, curs.lastrowid, user_id)


def modify(
    conn: Connection,
    id: int,
    project: ProjectUpdate,
    user_id: int,
    timezone_name: str | None = None,
) -> Project:
    """Update the fields the caller set; the caller owns the transaction."""
    params = model_to_dict(project, timezone_name, exclude_unset = True)

    # updated_at is always present, so anything else means a real change.
    if len(params) == 1:
        raise ValueError("No fields provided to update")

    fields = ", ".join(f"{key}=:{key}" for key in params)

    qry = f"""
        UPDATE project
        SET {fields}
        WHERE id=:id AND user_id=:user_id
    """

    params["id"] = id
    params["user_id"] = user_id

    curs = conn.execute(qry, params)

    if curs.rowcount == 1:
        return get_one(conn, id, user_id)

    raise Missing(msg = f"Project {id} not found")


def delete(conn: Connection, id: int, user_id: int) -> bool:
    """Delete the project only; its progress rows are not removed here.
    See ``data.progress.delete_by_project``."""
    qry = "delete from project where id=:id and user_id=:user_id"
    curs = conn.execute(qry, {"id": id, "user_id": user_id})
    if curs.rowcount != 1:
        raise Missing(msg = f"Project {id} not found")
    return True
