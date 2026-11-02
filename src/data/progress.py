from data import Connection

from model.progress import ProjectProgress, ProjectProgressCreate

from helper.time import resolve_timezone
from data.task import request_to_utc, stored_to_utc
import data.project as project_data


# The schema lives in backend/migrations. Progress has no user_id; ownership
# comes from its project, so every function checks the project belongs to
# the user first.


def row_to_model(row: tuple) -> ProjectProgress:
    return ProjectProgress(
        id = row[0],
        project_id = row[1],
        timestamp = stored_to_utc(row[2]),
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
    qry = "select * from project_progress where project_id = %s order by timestamp, id"
    rows = conn.execute(qry, (project_id,)).fetchall()
    return [row_to_model(row) for row in rows]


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
        VALUES (%(project_id)s, %(timestamp)s, %(completed_work)s, %(hours_spent)s,
                %(progress_notes)s, %(estimated_remaining_hours)s)
        RETURNING *
    """

    row = conn.execute(qry, params).fetchone()
    return row_to_model(row)


def delete_by_project(conn: Connection, project_id: int, user_id: int) -> int:
    """Delete every progress entry of the user's project.

    Returns how many were deleted, which may be zero. Raises Missing if the
    project isn't theirs. Deleting the project also deletes its progress.
    """
    project_data.get_one(conn, project_id, user_id)
    qry = "delete from project_progress where project_id = %s"
    curs = conn.execute(qry, (project_id,))
    return curs.rowcount
