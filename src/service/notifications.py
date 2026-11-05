"""Reminder scheduling: which reminders should exist, and the queue to match.

Deterministic and idempotent. ``reconcile_user`` works out every reminder
the user should get over the next ``HORIZON`` (one-off tasks and recurring
occurrences, with their own offsets) and brings the queue in line: missing
reminders are queued, pending ones that no longer apply are cancelled, and
the unique (reminder_key, scheduled_at) index means a reminder is never
queued twice. Running it again changes nothing.

Every path that changes tasks calls ``sync_after_commit`` once its
transaction has committed: the task API, the planner's writer, recurring
series and occurrence edits, and Google Calendar sync. The notification
worker also reconciles every user with a device every few minutes, which
rolls recurring reminders forward and repairs anything a crash between a
commit and its sync left behind. The agents never touch the queue.

Only reminders still ahead are managed here. One whose time has come
belongs to the worker, which checks it against the task again (``recheck``)
right before sending it, and drops it once its task has been under way
for LATE_GRACE.
"""

import logging
from datetime import date, datetime, timedelta, timezone

import data.notifications as queue
import data.recurring as recurring_data
import data.task as task_data
import service.recurring as recurring
from data import Connection
from error import Missing
from model.task import REMINDER_MAX_MINUTES

logger = logging.getLogger(__name__)

# How far ahead reminders are queued; the worker's sweep moves the window.
HORIZON = timedelta(days=14)

# A reminder still goes out until this long after its task started (so one
# set for "when it starts" isn't too late the moment it's due); after that
# it's dropped as no longer useful.
LATE_GRACE = timedelta(minutes=5)

# Advisory lock namespace (data.migrate uses 7_265_431): one reconcile per user at a time.
LOCK_NAMESPACE = 7_265_432

NOTIFICATION_TITLE = "Upcoming task"


# --- what a reminder says ----------------------------------------------------------

def task_key(task_id: int) -> str:
    return f"task:{task_id}"


def occurrence_key(recurring_task_id: int, day: date) -> str:
    return f"occurrence:{recurring_task_id}:{day.isoformat()}"


def lead_time(minutes: int) -> str:
    """'in 15 minutes', 'in 1 hour', 'in 1 day', ..."""
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days} day{'s' if days != 1 else ''}")
    if hours:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if mins:
        parts.append(f"{mins} minute{'s' if mins != 1 else ''}")
    return "in " + " ".join(parts)


def message(name: str, minutes: int) -> dict:
    body = f"{name} is starting now." if minutes == 0 else f"{name} starts {lead_time(minutes)}."
    return {"title": NOTIFICATION_TITLE, "body": body}


def _reminder(
    *, name: str, start: datetime, minutes: int, key: str, url: str,
    task_id: int | None = None, recurring_task_id: int | None = None, occurrence_date: date | None = None,
) -> queue.Reminder:
    payload = {
        **message(name, minutes),
        "url": url,
        "reminder_key": key,
        "task_id": task_id,
        "recurring_task_id": recurring_task_id,
        "occurrence_date": occurrence_date.isoformat() if occurrence_date else None,
    }
    return queue.Reminder(
        reminder_key=key, scheduled_at=start - timedelta(minutes=minutes), starts_at=start,
        payload=payload, task_id=task_id, recurring_task_id=recurring_task_id,
        occurrence_date=occurrence_date,
    )


def task_reminder(task) -> queue.Reminder:
    return _reminder(
        name=task.name, start=task.start_time, minutes=task.reminder_minutes_before,
        key=task_key(task.id), url=f"/calendar?task={task.id}", task_id=task.id,
    )


def occurrence_reminder(item) -> queue.Reminder:
    day = item.occurrence_date
    return _reminder(
        name=item.name, start=item.start_time, minutes=item.reminder_minutes_before,
        key=occurrence_key(item.recurring_task_id, day),
        url=f"/calendar?occurrence={item.recurring_task_id}:{day.isoformat()}",
        recurring_task_id=item.recurring_task_id, occurrence_date=day,
    )


# --- which reminders should exist -----------------------------------------------------

def desired(conn: Connection, user_id: int, now: datetime) -> list[queue.Reminder]:
    """Every reminder due in (now, now + HORIZON]: unfinished items with
    reminders on, whose reminder time is still ahead. A reminder whose time
    has already passed is never created (no stale reminders)."""
    window_end = now + HORIZON
    latest_start = window_end + timedelta(minutes=REMINDER_MAX_MINUTES)

    reminders = [task_reminder(t) for t in task_data.get_reminder_candidates(conn, user_id, now, latest_start)]
    reminders += [
        occurrence_reminder(o) for o in recurring.expand(conn, user_id, now, latest_start)
        if o.reminder_enabled and not o.completed and o.start_time > now
    ]
    return [r for r in reminders if now < r.scheduled_at <= window_end]


def recheck(conn: Connection, delivery: queue.Delivery, now: datetime) -> queue.Reminder | None:
    """The reminder ``delivery`` stands for, as it is right now; None if it no
    longer applies (deleted, completed, reminders off, moved, already started)."""
    try:
        if delivery.task_id is not None:
            task = task_data.get_one(conn, delivery.task_id, delivery.user_id)
            if task.completed or not task.reminder_enabled:
                return None
            current = task_reminder(task)
        elif delivery.recurring_task_id is not None and delivery.occurrence_date is not None:
            rule = recurring_data.get_one(conn, delivery.recurring_task_id, delivery.user_id)
            item = recurring.get_occurrence(conn, delivery.user_id, rule, delivery.occurrence_date)
            if item is None or item.completed or not item.reminder_enabled:
                return None
            current = occurrence_reminder(item)
        else:
            return None   # its task or series was deleted
    except Missing:
        return None

    if current.reminder_key != delivery.reminder_key or current.scheduled_at != delivery.scheduled_at:
        return None       # rescheduled: the reminder at the new time is another row
    if now > current.starts_at + LATE_GRACE:
        return None       # too late to be useful
    return current


# --- the queue to match ---------------------------------------------------------------

def reconcile_user(conn: Connection, user_id: int, now: datetime | None = None) -> dict[str, int]:
    """Bring the user's queued reminders in line with their tasks.

    Returns counts: ``queued`` (reminders that should exist) and
    ``cancelled``. A user with no active device gets no reminders queued.
    """
    now = now or datetime.now(timezone.utc)
    with conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (LOCK_NAMESPACE, user_id))

        wanted = desired(conn, user_id, now) if queue.has_active_device(conn, user_id) else []
        for reminder in wanted:
            queue.upsert_reminder(conn, user_id, reminder)

        keep = {(r.reminder_key, r.scheduled_at) for r in wanted}
        stale = [row_id for row_id, key, at in queue.future_pending(conn, user_id, now) if (key, at) not in keep]
        cancelled = queue.cancel(conn, stale, "No longer applies: the task changed or reminders are off")

    return {"queued": len(wanted), "cancelled": cancelled}


def sync_after_commit(conn: Connection, user_id: int) -> None:
    """``reconcile_user`` for a path that just committed a task change.

    Never raises: the change is already saved, and the worker's next sweep
    repairs anything this misses.
    """
    try:
        reconcile_user(conn, user_id)
    except Exception:
        logger.exception("Reminder sync failed for user %s; the worker's sweep will retry", user_id)
