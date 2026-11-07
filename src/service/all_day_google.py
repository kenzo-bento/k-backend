"""All-day tasks as all-day Google Calendar events.

Each all-day task is one Google event with ``start.date`` / ``end.date``
(Google's end date is exclusive; K.'s ``end_date`` is inclusive) and a
private ``k_all_day_id`` property, linked in ``all_day_google_map``. Both
sides are reconciled like timed tasks (service.integration): the side with
the later ``updated`` / ``updated_at`` wins, and a deletion in K. is
recorded in ``xall_day_task`` so the event is never imported back.

An event that changes kind in Google moves the item between the tables:
a timed task whose event became all-day becomes an all-day task, and the
other way round. Neither is archived, so the event stays linked.

Pushes run after the K. change commits and never raise: a failure is
logged, and the next sync reconciles on ``updated_at``.

service.integration imports this module for the sync, so it imports
service.integration lazily.
"""

import logging
from datetime import date, datetime, timedelta, timezone

import data.all_day as all_day_data
import data.all_day_google as links
import data.mapping as mapping
import data.task as task_data
import data.user as user_data
import data.xtasks as xtasks
from data import Connection, get_db
from error import Missing
from helper.time import resolve_timezone
from model.all_day import AllDayTask, AllDayTaskCreate, AllDayTaskUpdate
from model.task import TaskCreate

logger = logging.getLogger(__name__)

# Private extended property holding the all-day task id on events K. made.
K_ALL_DAY_PROPERTY = "k_all_day_id"


def _google():
    import service.integration as integration
    return integration


def to_google_event(task: AllDayTask) -> dict:
    """The event body for an all-day task. ``dateTime`` is cleared
    explicitly, so a patch can turn a timed event all-day."""
    return {
        "summary": task.name,
        "start": {"date": task.start_date.isoformat(), "dateTime": None},
        "end": {"date": (task.end_date + timedelta(days=1)).isoformat(), "dateTime": None},
        "extendedProperties": {"private": {K_ALL_DAY_PROPERTY: str(task.id)}},
    }


def event_dates(event: dict) -> tuple[date, date] | None:
    """(start_date, inclusive end_date) of an all-day event, or None."""
    start = event.get("start", {}).get("date")
    if not start:
        return None
    first = date.fromisoformat(start)
    end = event.get("end", {}).get("date")
    last = date.fromisoformat(end) - timedelta(days=1) if end else first
    return first, max(first, last)


def _property(event: dict, name: str) -> int | None:
    value = event.get("extendedProperties", {}).get("private", {}).get(name)
    return int(value) if value and value.isdigit() else None


def _today(conn: Connection, user_id: int) -> date:
    try:
        tz = resolve_timezone(user_data.get_one_by_id(conn, user_id).timezone)
    except Missing:
        tz = timezone.utc
    return datetime.now(tz).date()


# --- K. -> Google ----------------------------------------------------------------

def _insert(service, calendar_id: str, task: AllDayTask) -> dict:
    return _google()._execute(service.events().insert(calendarId=calendar_id, body=to_google_event(task)))


def _patch(service, calendar_id: str, event_id: str, task: AllDayTask) -> dict:
    return _google()._execute(service.events().patch(
        calendarId=calendar_id, eventId=event_id, body=to_google_event(task),
    ))


def push(conn: Connection, user_id: int, task: AllDayTask) -> None:
    """Mirror a created or modified all-day task to Google Calendar.

    Patches the linked event; creates and links one if the task has none
    yet, or if its event has been deleted in Google.
    """
    integration = _google()
    if not integration.get_connection_status(conn, user_id)["connected"]:
        return

    try:
        service, calendar_id = integration.get_calendar_service(conn, user_id)
        try:
            event_id = links.get_event_id(conn, user_id, task.id)
        except Missing:
            event_id = None

        if event_id is not None:
            try:
                _patch(service, calendar_id, event_id, task)
                return
            except integration.GoogleAPIError as exc:
                if exc.status not in (404, 410):
                    raise
            with conn:
                links.delete_by_event(conn, user_id, event_id)

        created = _insert(service, calendar_id, task)
        with conn:
            links.create(conn, user_id, task.id, created["id"])
    except Missing:
        pass  # Disconnected meanwhile, or access revoked.
    except Exception:
        logger.exception("Failed to push all-day task %s to Google Calendar", task.id)


def push_delete(conn: Connection, user_id: int, google_event_id: str | None) -> None:
    """Delete a deleted all-day task's event; see integration.push_task_delete."""
    _google().push_task_delete(conn, user_id, google_event_id)


def archive(conn: Connection, user_id: int, id: int) -> tuple[AllDayTask, str | None]:
    """Delete an all-day task, archiving it with its Google event; the
    caller owns the transaction. Returns the task as it was and its event
    (for ``push_delete`` once the transaction commits)."""
    try:
        event_id = links.get_event_id(conn, user_id, id)
    except Missing:
        event_id = None
    task = all_day_data.archive(conn, id, user_id, google_event_id=event_id)
    links.delete_by_task(conn, user_id, id)
    return task, event_id


def backfill() -> dict[str, int]:
    """Run at startup: push every all-day task, not yet over, of a connected
    user that has no Google event (those made before all-day sync existed).
    Idempotent and best effort."""
    conn = get_db()
    pushed = 0
    try:
        for user_id, task_id in links.unlinked_to_push(conn):
            try:
                push(conn, user_id, all_day_data.get_one(conn, task_id, user_id))
                pushed += 1
            except Missing:
                pass
    except Exception:
        logger.exception("All-day Google backfill failed; it runs again on the next start")
    finally:
        conn.close()
    logger.info("All-day Google backfill: pushed %s", pushed)
    return {"pushed": pushed}


# --- Google -> K. ------------------------------------------------------------------

def handles(conn: Connection, user_id: int, event: dict) -> bool:
    """Whether the sync should reconcile ``event`` here rather than as a
    timed task. Links are checked before kinds, so an event that changed
    kind still reaches the item it belongs to. Recurring events are
    decided before this is asked."""
    event_id = event["id"]
    try:
        links.get_task_id(conn, user_id, event_id)
        return True
    except Missing:
        pass
    try:
        mapping.get_task_id(conn, user_id, event_id)
        return False
    except Missing:
        pass
    if links.is_deleted_event(conn, user_id, event_id):
        return True
    if xtasks.is_deleted_event(conn, user_id, event_id):
        return False
    if _property(event, K_ALL_DAY_PROPERTY) is not None:
        return True
    if _property(event, _google().K_TASK_PROPERTY) is not None:
        return False
    if task_data.get_by_source(conn, user_id, event_id) is not None:
        return False
    if all_day_data.get_by_source(conn, user_id, event_id) is not None:
        return True
    return event_dates(event) is not None


def _linked(conn: Connection, user_id: int, event: dict) -> tuple[bool, AllDayTask | None]:
    """Whether the event belongs to an all-day task, and that task if it
    still exists (see integration._linked_task). Relinks it if the link was
    lost (a reconnect, or a push that hadn't stored it yet)."""
    event_id = event["id"]
    try:
        task_id = links.get_task_id(conn, user_id, event_id)
    except Missing:
        task_id = _property(event, K_ALL_DAY_PROPERTY)
        if task_id is None:
            source = all_day_data.get_by_source(conn, user_id, event_id)
            if source is None:
                return False, None
            task_id = source.id

    try:
        task = all_day_data.get_one(conn, task_id, user_id)
    except Missing:
        with conn:
            links.delete_by_event(conn, user_id, event_id)
        return True, None

    with conn:
        links.create(conn, user_id, task.id, event_id)
    return True, task


def reconcile(conn: Connection, service, calendar_id: str, user_id: int, event: dict) -> str:
    """Apply one changed Google event to an all-day task; returns what
    happened, like integration._reconcile_event."""
    integration = _google()
    event_id = event["id"]
    cancelled = event.get("status") == "cancelled"
    event_updated = integration._parse_google_time(event["updated"]) if event.get("updated") else None

    # ---- Event of an all-day task the user deleted in K.
    if links.is_deleted_event(conn, user_id, event_id):
        if cancelled:
            return "ignored"
        integration._delete_event(service, calendar_id, event_id)
        return "deleted_remote"

    linked, task = _linked(conn, user_id, event)
    if linked and task is None:
        return "unlinked"

    # ---- Event deleted in Google
    if cancelled:
        if task is None:
            return "ignored"
        if event_updated is not None and task.updated_at > event_updated:
            # Edited in K. after Google deleted it: K. wins.
            created = _insert(service, calendar_id, task)
            with conn:
                links.delete_by_event(conn, user_id, event_id)
                links.create(conn, user_id, task.id, created["id"])
                all_day_data.modify(conn, task.id, AllDayTaskUpdate(name=task.name), user_id,
                                    updated_at=integration._parse_google_time(created["updated"]))
            return "pushed"
        with conn:
            all_day_data.archive(conn, task.id, user_id, google_event_id=event_id)
            links.delete_by_task(conn, user_id, task.id)
        return "deleted"

    dates = event_dates(event)

    # ---- Event never seen before: import it
    if task is None:
        if dates is None or dates[1] < _today(conn, user_id):
            return "ignored"
        draft = AllDayTaskCreate(
            name=event.get("summary") or integration.IMPORTED_NAME,
            start_date=dates[0], end_date=dates[1], priority=integration.IMPORTED_PRIORITY,
            fixed=True, category=integration.IMPORTED_CATEGORY,
        )
        with conn:
            [created] = all_day_data.create(conn, [draft], user_id, updated_at=event_updated, source=event_id)
            links.create(conn, user_id, created.id, event_id)
        return "imported"

    # ---- Linked event changed: newer side wins
    if event_updated is None or task.updated_at == event_updated:
        return "unchanged"

    if task.updated_at > event_updated:
        patched = _patch(service, calendar_id, event_id, task)
        with conn:
            all_day_data.modify(conn, task.id, AllDayTaskUpdate(name=task.name), user_id,
                                updated_at=integration._parse_google_time(patched["updated"]))
        return "pushed"

    if dates is None:
        times = integration._event_times(event)
        if times is None or times[1] <= times[0]:
            return "skipped"
        _to_timed(conn, user_id, task, event_id, times, event_updated)
        return "converted"

    with conn:
        all_day_data.modify(
            conn, task.id,
            AllDayTaskUpdate(name=event.get("summary") or task.name, start_date=dates[0], end_date=dates[1]),
            user_id, updated_at=event_updated,
        )
    return "pulled"


def _to_timed(conn, user_id: int, task: AllDayTask, event_id: str, times, event_updated) -> None:
    """The all-day task's event got a time in Google: it becomes a timed task."""
    start, end = times
    draft = TaskCreate(name=task.name, start_time=start, end_time=end, priority=task.priority,
                       fixed=task.fixed, category=task.category, project_id=task.project_id)
    with conn:
        links.delete_by_task(conn, user_id, task.id)
        all_day_data.delete(conn, task.id, user_id)
        [created] = task_data.create(conn, [draft], user_id, updated_at=event_updated,
                                     source=task.source or event_id)
        if task.completed:
            from model.task import TaskUpdate
            task_data.modify(conn, created.id, TaskUpdate(completed=True, fixed=task.fixed), user_id,
                             updated_at=event_updated)
        mapping.create(conn, user_id=user_id, task_id=created.id, google_event_id=event_id)


def to_all_day(conn: Connection, user_id: int, task, event: dict, event_updated) -> bool:
    """A timed task's event became all-day in Google: it becomes an all-day
    task, linked to the same event. Returns False if the event has no
    dates. Called by integration._reconcile_event once Google has won."""
    dates = event_dates(event)
    if dates is None:
        return False
    draft = AllDayTaskCreate(name=event.get("summary") or task.name, start_date=dates[0], end_date=dates[1],
                             priority=task.priority, fixed=task.fixed, category=task.category,
                             project_id=task.project_id)
    with conn:
        mapping.delete_by_task(conn, user_id, task.id)
        task_data.delete(conn, task.id, user_id)
        [created] = all_day_data.create(conn, [draft], user_id, updated_at=event_updated,
                                        source=task.source or event["id"])
        if task.completed:
            all_day_data.modify(conn, created.id, AllDayTaskUpdate(completed=True), user_id,
                                updated_at=event_updated)
        links.create(conn, user_id, created.id, event["id"])
    return True
