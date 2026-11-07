"""All-day tasks: items for a whole day or a run of days, with no time.

They never block time, so nothing here checks for overlaps. Every change
commits first, then brings the reminder queue in line
(``notifications.sync_after_commit``) and is mirrored to Google Calendar
as an all-day event (service.all_day_google).

The ``apply_*`` functions are for the planner's writer
(service.prompt.create), which runs them inside its own transaction,
then syncs reminders and pushes to Google once it commits.
"""

from datetime import date

import data.all_day as data
import service.all_day_google as google
import service.notifications as notifications
from data import Connection
from model.all_day import AllDayTask, AllDayTaskCreate, AllDayTaskUpdate


def get_range(conn: Connection, user_id: int, first: date, last: date) -> list[AllDayTask]:
    """All-day tasks covering any day in ``first``..``last``, both inclusive."""
    if last < first:
        raise ValueError("end must be on or after start")
    return data.get_range(conn, user_id, first, last)


def get_one(conn: Connection, id: int, user_id: int) -> AllDayTask:
    return data.get_one(conn, id, user_id)


def create(conn: Connection, user_id: int, task: AllDayTaskCreate) -> AllDayTask:
    with conn:
        [created] = data.create(conn, [task], user_id)
    notifications.sync_after_commit(conn, user_id)
    google.push(conn, user_id, created)
    return created


def modify(conn: Connection, id: int, update: AllDayTaskUpdate, user_id: int) -> AllDayTask:
    with conn:
        modified = data.modify(conn, id, update, user_id)
    notifications.sync_after_commit(conn, user_id)
    google.push(conn, user_id, modified)
    return modified


def complete(conn: Connection, id: int, user_id: int, done: bool) -> AllDayTask:
    return modify(conn, id, AllDayTaskUpdate(completed=done), user_id)


def delete(conn: Connection, id: int, user_id: int) -> None:
    """Delete an all-day task, archiving it in ``xall_day_task``, and
    delete its Google event."""
    with conn:
        _, event_id = google.archive(conn, user_id, id)
    notifications.sync_after_commit(conn, user_id)
    google.push_delete(conn, user_id, event_id)


# --- inside the planner's transaction ------------------------------------------

def apply_create(conn: Connection, user_id: int, tasks: list[AllDayTaskCreate]) -> list[AllDayTask]:
    return data.create(conn, tasks, user_id) if tasks else []


def apply_modify(conn: Connection, id: int, update: AllDayTaskUpdate, user_id: int) -> AllDayTask:
    return data.modify(conn, id, update, user_id)


def apply_delete(conn: Connection, id: int, user_id: int) -> tuple[AllDayTask, str | None]:
    """Archive and delete; returns the task as it was and its Google event,
    for ``push_delete`` once the transaction commits."""
    return google.archive(conn, user_id, id)
