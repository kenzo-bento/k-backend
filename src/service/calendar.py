"""The user's schedule for a range: one-off tasks plus recurring occurrences.

Everything that needs to know what blocks the user's time reads it here:
the calendar API, the agents' tools, the validator and the weekly review.
Occurrences aren't stored, so each read expands them for its own range.
"""

from datetime import datetime

import data.task as task_data
import service.recurring as recurring
from data import Connection, get_db
from model.task import CalendarItem


def get_items(conn: Connection, user_id: int, start: datetime, end: datetime) -> list[CalendarItem]:
    """Tasks and occurrences overlapping ``start``..``end``, earliest first."""
    tasks = [CalendarItem.from_task(task) for task in task_data.get_overlapping(conn, user_id, start, end)]
    occurrences = [CalendarItem.from_occurrence(o) for o in recurring.expand(conn, user_id, start, end)]
    return sorted([*tasks, *occurrences], key=lambda item: (item.start_time, item.kind, item.id or 0))


def load_items(user_id: int, start: datetime, end: datetime) -> list[CalendarItem]:
    """``get_items`` on a short-lived connection of its own."""
    conn = get_db()
    try:
        return get_items(conn, user_id, start, end)
    finally:
        conn.close()


def item_label(item: CalendarItem) -> str:
    """How issues name an item: ``task 5`` or ``occurrence of recurring
    task 3 on 2027-01-04``."""
    if item.kind == "task":
        return f"task {item.id}"
    return f"occurrence of recurring task {item.recurring_task_id} on {item.occurrence_date.isoformat()}"


def synthetic_id(recurring_task_id: int, occurrence_date) -> int:
    """A negative stand-in id for an occurrence, unique per (rule, date),
    for code that needs Task objects (the metrics). Never stored or shown."""
    return -(recurring_task_id * 10_000_000 + occurrence_date.toordinal())


def as_task(item: CalendarItem):
    """A calendar item as a Task, for code that works on tasks."""
    from datetime import timezone as dt_timezone

    from model.task import Task

    return Task(
        id=item.id if item.id is not None else synthetic_id(item.recurring_task_id, item.occurrence_date),
        name=item.name,
        start_time=item.start_time,
        end_time=item.end_time,
        completed=item.completed,
        priority=item.priority,
        fixed=item.fixed,
        category=item.category,
        updated_at=datetime.now(dt_timezone.utc),
        source=item.source,
        project_id=item.project_id,
    )


def find_overlap(
    conn: Connection,
    user_id: int,
    start: datetime,
    end: datetime,
    exclude: tuple[int, object] | None = None,
) -> CalendarItem | None:
    """The first unfinished task or occurrence overlapping ``start``..``end``
    (back-to-back is fine), or None. ``exclude`` is the (recurring_task_id,
    occurrence_date) of an occurrence being moved, which doesn't clash with
    itself."""
    for item in get_items(conn, user_id, start, end):
        if item.completed:
            continue
        if exclude is not None and (item.recurring_task_id, item.occurrence_date) == exclude:
            continue
        if item.start_time < end and item.end_time > start:
            return item
    return None
