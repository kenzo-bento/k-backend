from datetime import datetime
from sqlite3 import Connection

from model.progress import ProjectProgress, ProjectProgressCreate
from error import Missing

from helper.time import resolve_timezone
from data.task import request_to_utc, stored_to_utc
import data.project as project_data


def create_tables(conn: Connection) -> None:
    # Progress has no user_id; ownership comes from its project, so every
    # function checks the project belongs to the user first.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS project_progress (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            timestamp TEXT NOT NULL,
            completed_work TEXT NOT NULL,
            hours_spent REAL,
            progress_notes TEXT,
            estimated_remaining_hours REAL
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS project_progress_project
        ON project_progress (project_id, timestamp)
    """)


def row_to_model(row: tuple) -> ProjectProgress:
    return ProjectProgress(
        id = row[0],
        project_id = row[1],
        timestamp = stored_to_utc(datetime.fromisoformat(row[2])),
        completed_work = row[3],
        hours_spent = row[4],
        progress_notes = row[5],
        estimated_remaining_hours = row[6],
    )


def model_to_dict(progress: ProjectProgressCreate, timezone_name: str | None = None) -> dict:
    """Flatten a progress entry into column values. An offset-less
    timestamp is the user's wall clock; see ``request_to_utc``."""
    data = progress.model_dump()
    tz = resolve_timezone(timezone_name)
    data["timestamp"] = request_to_utc(progress.timestamp, tz).isoformat()
    return data


def get_by_project(conn: Connection, project_id: int, user_id: int) -> list[ProjectProgress]:
    """The project's progress entries, oldest first."""
    project_data.get_one(conn, project_id, user_id)
    qry = "select * from project_progress where project_id = ?"
    rows = conn.execute(qry, (project_id,)).fetchall()
    return sorted((row_to_model(row) for row in rows), key = lambda entry: entry.timestamp)


def create(
    conn: Connection,
    progress: ProjectProgressCreate,
    user_id: int,
    timezone_name: str | None = None,
) -> ProjectProgress:
    """Insert a progress entry for one of the user's projects; the caller
    owns the transaction. Raises Missing if the project isn't theirs."""
    project_data.get_one(conn, progress.project_id, user_id)
    params = model_to_dict(progress, timezone_name)

    qry = """
        INSERT INTO project_progress
        (project_id, timestamp, completed_work, hours_spent,
         progress_notes, estimated_remaining_hours)
        VALUES (:project_id, :timestamp, :completed_work, :hours_spent,
                :progress_notes, :estimated_remaining_hours)
    """

    curs = conn.execute(qry, params)
    row = conn.execute(
        "select * from project_progress where id = ?", (curs.lastrowid,)
    ).fetchone()
    return row_to_model(row)


def delete_by_project(conn: Connection, project_id: int, user_id: int) -> int:
    """Delete every progress entry of the user's project.

    Returns how many were deleted, which may be zero. Raises Missing if the
    project isn't theirs, so call it before ``data.project.delete``.
    """
    project_data.get_one(conn, project_id, user_id)
    qry = "delete from project_progress where project_id = ?"
    curs = conn.execute(qry, (project_id,))
    return curs.rowcount
