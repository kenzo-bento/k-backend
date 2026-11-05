from data import Connection

from model.task import Task, TaskUpdate, TaskCreate
import data.task as data
import service.integration as integration
import service.notifications as notifications
from error import Overlap
from helper.time import resolve_timezone

def get_all(conn: Connection, user_id: int) -> list[Task]:
    return data.get_all(conn, user_id)

def get_one(conn: Connection, id: int, user_id: int) -> Task:
    return data.get_one(conn, id, user_id)

def get_next_week(conn: Connection, user_id: int) -> list[Task]:
    return data.get_next_week(conn, user_id)

def create(
    conn: Connection,
    user_id: int,
    task: TaskCreate,
    timezone: str | None = None,
) -> Task:
    """Create one task directly, without the planner.

    Offset-less times are read as the user's local time. The task may not
    overlap any of the user's unfinished tasks or recurring occurrences
    (back-to-back is fine); an overlap raises ``Overlap`` naming what it
    collides with. The new task is mirrored to Google Calendar after it
    commits.
    """
    from service.calendar import find_overlap

    tz = resolve_timezone(timezone)
    start = data.request_to_utc(task.start_time, tz)
    end = data.request_to_utc(task.end_time, tz)

    with conn:
        other = find_overlap(conn, user_id, start, end)
        if other is not None:
            raise Overlap(msg=f'Overlaps "{other.name}"')

        [created] = data.create(conn, [task], user_id, timezone)

    notifications.sync_after_commit(conn, user_id)
    integration.push_task(conn, user_id, created)

    return created

def modify(
    conn: Connection,
    id: int,
    task: TaskUpdate,
    user_id: int,
    timezone: str | None = None,
) -> Task:
    """Update a task, reading any offset-less time as the user's local time.

    The change is mirrored to Google Calendar after it commits.
    """
    with conn:
        modified = data.modify(conn, id, task, user_id, timezone)

    notifications.sync_after_commit(conn, user_id)
    integration.push_task(conn, user_id, modified)

    return modified

def delete(conn: Connection, id: int, user_id: int) -> None:
    """Delete a task, archiving it in xtasks, and delete its Google event."""
    with conn:
        event_id = integration.archive_task(conn, user_id, id)

    notifications.sync_after_commit(conn, user_id)
    integration.push_task_delete(conn, user_id, event_id)
