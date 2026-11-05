"""Recurring tasks: rules plus exceptions, expanded on read.

A recurring task is a rule ("Gym, Mondays 18:00-19:00 London time"). Its
occurrences are never stored. ``expand`` derives them for any range from
the rule and its exceptions, so the calendar shows them in any week or
month, and the agents and the validator see them as commitments.

An occurrence is identified by (recurring_task_id, occurrence_date). How
one differs from its rule is an exception: ``moved`` (other times),
``cancelled`` (doesn't happen) or ``completed`` (checked off, possibly at
moved times). An edit beyond time and completion (name, priority, project)
detaches the occurrence: it becomes an ordinary one-off task and its date
is cancelled in the series.

Editing a series only affects today onward. A change to its timing
(weekday, times, timezone, start date) ends the rule yesterday and
continues it as a new rule from today, so past occurrences keep the times
they had. Future exceptions move to the new rule when their date is still
one of its occurrences, and are dropped otherwise: there is nothing left
for them to apply to. Other changes (title, category, fixed) are made in
place. A rule that hasn't started yet is always changed in place.

Deleting a series ends it yesterday, so past occurrences and their
exceptions stay as history (the calendar and the weekly review read them).
A series that hasn't started yet has no history and is deleted outright.

Every occurrence-level change is pushed to Google as an override of one
instance of the series' recurring event.
"""

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import data.exceptions as exceptions_data
import data.recurring as recurring_data
import data.recurring_google as recurring_google
import data.task as task_data
import service.integration as integration
from data import Connection, get_db
from error import Missing
from helper.time import resolve_timezone
from model.task import (
    Occurrence,
    RecurringException,
    RecurringTask,
    RecurringTaskCreate,
    RecurringTaskUpdate,
    Task,
    TaskCreate,
    TaskUpdate,
)

logger = logging.getLogger(__name__)

# Rules carry no priority; their occurrences get the default.
OCCURRENCE_PRIORITY = 3

# Fields whose change moves occurrences, so a started series is split.
TIMING_FIELDS = {"day_of_week", "start_time", "end_time", "timezone", "start_date"}


# --- dates and times -------------------------------------------------------

def occurrence_dates(rule: RecurringTask, first: date, last: date) -> list[date]:
    """The rule's dates from ``first`` to ``last`` inclusive, within its own
    ``start_date``..``end_date``."""
    first = max(first, rule.start_date)
    if rule.end_date is not None:
        last = min(last, rule.end_date)
    if first > last:
        return []

    day = first + timedelta(days=(rule.day_of_week - first.weekday()) % 7)
    dates = []
    while day <= last:
        dates.append(day)
        day += timedelta(days=7)
    return dates


def is_occurrence_date(rule: RecurringTask, day: date) -> bool:
    return occurrence_dates(rule, day, day) == [day]


def occurrence_task(rule: RecurringTask, day: date) -> TaskCreate:
    """The task for the rule's occurrence on ``day``, with UTC times.

    The rule's times are wall-clock times in its own timezone, so an
    occurrence stays at the same local hour across daylight-saving changes.
    An end time at or before the start time ends the next day (23:00-01:00).
    """
    tz = resolve_timezone(rule.timezone)
    start = datetime.combine(day, rule.start_time, tzinfo=tz)
    end = datetime.combine(day, rule.end_time, tzinfo=tz)
    if end <= start:
        end = datetime.combine(day + timedelta(days=1), rule.end_time, tzinfo=tz)

    return TaskCreate(
        name=rule.title,
        start_time=start.astimezone(timezone.utc),
        end_time=end.astimezone(timezone.utc),
        priority=OCCURRENCE_PRIORITY,
        fixed=rule.fixed,
        category=rule.category,
        reminder_enabled=rule.reminder_enabled,
        reminder_minutes_before=rule.reminder_minutes_before,
    )


def today(rule: RecurringTask) -> date:
    """Today in the rule's own timezone."""
    return datetime.now(resolve_timezone(rule.timezone)).date()


# --- expansion -------------------------------------------------------------

def occurrence(rule: RecurringTask, day: date, exception: RecurringException | None) -> Occurrence | None:
    """The rule's occurrence on ``day`` with ``exception`` applied; None if
    it's cancelled."""
    base = occurrence_task(rule, day)
    start, end = base.start_time, base.end_time

    if exception is not None:
        if exception.kind == "cancelled":
            return None
        if exception.new_start_time is not None:
            start, end = exception.new_start_time, exception.new_end_time

    return Occurrence(
        recurring_task_id=rule.id,
        occurrence_date=day,
        name=rule.title,
        start_time=start,
        end_time=end,
        completed=exception is not None and exception.kind == "completed",
        fixed=rule.fixed,
        category=rule.category,
        priority=OCCURRENCE_PRIORITY,
        is_exception=exception is not None,
        moved=(start, end) != (base.start_time, base.end_time),
        reminder_enabled=rule.reminder_enabled,
        reminder_minutes_before=rule.reminder_minutes_before,
    )


def expand_rules(
    rules: list[RecurringTask],
    exceptions: list[RecurringException],
    start: datetime,
    end: datetime,
) -> list[Occurrence]:
    """Pure expansion: the rules' occurrences overlapping ``start``..``end``,
    with ``exceptions`` applied, earliest first.

    An occurrence moved into the range from a date outside it is included,
    and one moved out of the range is not, so ``exceptions`` must include
    every exception whose new times overlap the range.
    """
    by_key = {(e.recurring_task_id, e.occurrence_date): e for e in exceptions}
    # A day of slack covers zones away from UTC and runs past midnight.
    first = start.astimezone(timezone.utc).date() - timedelta(days=1)
    last = end.astimezone(timezone.utc).date() + timedelta(days=1)

    occurrences = []
    for rule in rules:
        days = set(occurrence_dates(rule, first, last))
        # Occurrences moved here from a date outside the range.
        days |= {
            e.occurrence_date for e in exceptions
            if e.recurring_task_id == rule.id and e.new_start_time is not None
            and is_occurrence_date(rule, e.occurrence_date)
        }
        for day in days:
            item = occurrence(rule, day, by_key.get((rule.id, day)))
            if item is not None and item.start_time < end and item.end_time > start:
                occurrences.append(item)

    return sorted(occurrences, key=lambda o: (o.start_time, o.recurring_task_id))


def expand(conn: Connection, user_id: int, start: datetime, end: datetime) -> list[Occurrence]:
    """The user's recurring occurrences overlapping ``start``..``end``, with
    exceptions applied, earliest first."""
    first = start.astimezone(timezone.utc).date() - timedelta(days=1)
    last = end.astimezone(timezone.utc).date() + timedelta(days=1)

    exceptions = exceptions_data.get_in_range(conn, user_id, first, last, start, end)
    rules = {rule.id: rule for rule in recurring_data.get_in_range(conn, user_id, first, last)}
    # A rule whose own dates are outside the range can still have an
    # occurrence moved into it.
    for rule_id in {e.recurring_task_id for e in exceptions} - set(rules):
        rules[rule_id] = recurring_data.get_one(conn, rule_id, user_id)

    return expand_rules(list(rules.values()), exceptions, start, end)


def get_occurrence(conn: Connection, user_id: int, rule: RecurringTask, day: date) -> Occurrence | None:
    """One occurrence as it currently is; None if cancelled. Raises Missing
    if ``day`` isn't one of the rule's dates."""
    if not is_occurrence_date(rule, day):
        raise Missing(msg=f"{rule.title} has no occurrence on {day.isoformat()}")
    return occurrence(rule, day, exceptions_data.get_one(conn, user_id, rule.id, day))


# --- series ----------------------------------------------------------------

def create(conn: Connection, user_id: int, rules: list[RecurringTaskCreate]) -> list[RecurringTask]:
    """Create recurring tasks; the caller owns the transaction and pushes
    them to Google (``push_series``) once it commits."""
    return recurring_data.create(conn, rules, user_id)


@dataclass
class SeriesChange:
    """What a series edit or delete did, for pushing to Google after commit."""
    rule: RecurringTask | None          # the rule in effect now (None: deleted)
    ended: RecurringTask | None = None  # the old rule, when it was split or ended
    deleted_event: str | None = None    # Google event of a hard-deleted rule


def apply_modify(conn: Connection, id: int, update: RecurringTaskUpdate, user_id: int) -> SeriesChange:
    """Change a recurring task from today onward; the caller owns the
    transaction. See the module docstring for how."""
    rule = recurring_data.get_one(conn, id, user_id)
    changes = update.model_dump(exclude_unset=True, exclude_none=True)
    if "end_date" in update.model_fields_set:
        changes["end_date"] = update.end_date
    if not changes:
        raise ValueError("No fields provided to update")

    current = rule.model_dump()
    timing_changed = any(field in TIMING_FIELDS and changes[field] != current[field] for field in changes)
    first_day = today(rule)

    if not timing_changed or rule.start_date >= first_day:
        updated = recurring_data.modify(conn, id, update, user_id)
        if timing_changed:
            _keep_matching_exceptions(conn, user_id, rule.id, updated, rule.id, date.min)
        return SeriesChange(rule=updated)

    # Split: the old rule keeps the past, a new rule takes over from today.
    values = {**current, **changes}
    del values["id"]
    values["start_date"] = max(values["start_date"], first_day)
    [successor] = recurring_data.create(conn, [RecurringTaskCreate(**values)], user_id)
    ended = recurring_data.modify(conn, id, RecurringTaskUpdate(end_date=first_day - timedelta(days=1)), user_id)
    _keep_matching_exceptions(conn, user_id, rule.id, successor, successor.id, first_day)
    return SeriesChange(rule=successor, ended=ended)


def _keep_matching_exceptions(
    conn: Connection,
    user_id: int,
    from_id: int,
    rule: RecurringTask,
    to_id: int,
    first: date,
) -> None:
    """Exceptions of ``from_id`` on or after ``first`` move to ``to_id`` when
    their date is still an occurrence of ``rule``; the rest are dropped."""
    upcoming = [e for e in exceptions_data.get_for_rule(conn, user_id, from_id) if e.occurrence_date >= first]
    keep = [e.occurrence_date for e in upcoming if is_occurrence_date(rule, e.occurrence_date)]
    drop = [e.occurrence_date for e in upcoming if e.occurrence_date not in keep]

    for day in drop:
        exceptions_data.delete(conn, user_id, from_id, day)
    if to_id != from_id:
        exceptions_data.move_to_rule(conn, from_id, to_id, keep)


def apply_delete(conn: Connection, id: int, user_id: int) -> SeriesChange:
    """End a recurring task yesterday, or delete it if it hasn't started;
    the caller owns the transaction."""
    rule = recurring_data.get_one(conn, id, user_id)
    first_day = today(rule)

    if rule.start_date >= first_day:
        try:
            event_id = recurring_google.get_event_id(conn, user_id, id)
        except Missing:
            event_id = None
        recurring_google.delete_by_rule(conn, user_id, id)
        recurring_data.delete(conn, id, user_id)
        return SeriesChange(rule=None, deleted_event=event_id)

    yesterday = first_day - timedelta(days=1)
    exceptions_data.delete_from(conn, id, first_day)
    if rule.end_date is not None and rule.end_date <= yesterday:
        return SeriesChange(rule=None, ended=rule)  # already over
    ended = recurring_data.modify(conn, id, RecurringTaskUpdate(end_date=yesterday), user_id)
    return SeriesChange(rule=None, ended=ended)


def push_change(conn: Connection, user_id: int, change: SeriesChange) -> None:
    """Mirror a committed series change to Google (best effort)."""
    if change.deleted_event:
        integration.push_series_delete(conn, user_id, change.deleted_event)
    if change.ended is not None:
        integration.push_series(conn, user_id, change.ended.id)
    if change.rule is not None:
        integration.push_series(conn, user_id, change.rule.id)


def modify(conn: Connection, id: int, update: RecurringTaskUpdate, user_id: int) -> RecurringTask:
    """``apply_modify`` in its own transaction, mirrored to Google. Returns
    the rule in effect from today (a new one if the series was split)."""
    with conn:
        change = apply_modify(conn, id, update, user_id)
    _sync_reminders(conn, user_id)
    push_change(conn, user_id, change)
    return change.rule


def delete(conn: Connection, id: int, user_id: int) -> None:
    """``apply_delete`` in its own transaction, mirrored to Google."""
    with conn:
        change = apply_delete(conn, id, user_id)
    _sync_reminders(conn, user_id)
    push_change(conn, user_id, change)


# --- single occurrences ----------------------------------------------------
# Each apply_* function works inside the caller's transaction; push the
# occurrence to Google (``integration.push_occurrence``) once it commits.

def _rule_and_occurrence(conn, user_id, recurring_task_id, day) -> tuple[RecurringTask, RecurringException | None]:
    rule = recurring_data.get_one(conn, recurring_task_id, user_id)
    if not is_occurrence_date(rule, day):
        raise Missing(msg=f"{rule.title} has no occurrence on {day.isoformat()}")
    return rule, exceptions_data.get_one(conn, user_id, rule.id, day)


def apply_move(
    conn: Connection,
    user_id: int,
    recurring_task_id: int,
    day: date,
    new_start: datetime,
    new_end: datetime,
) -> RecurringException | None:
    """Move one occurrence. Moving it back to the rule's own times removes
    the exception; a completed occurrence stays completed."""
    if new_end <= new_start:
        raise ValueError("new_end_time must be after new_start_time")
    rule, current = _rule_and_occurrence(conn, user_id, recurring_task_id, day)
    completed = current is not None and current.kind == "completed"
    base = occurrence_task(rule, day)
    at_rule_times = (new_start, new_end) == (base.start_time, base.end_time)

    if at_rule_times and not completed:
        exceptions_data.delete(conn, user_id, rule.id, day)
        return None
    return exceptions_data.upsert(
        conn, user_id, rule.id, day,
        "completed" if completed else "moved",
        None if at_rule_times else new_start,
        None if at_rule_times else new_end,
    )


def apply_cancel(conn: Connection, user_id: int, recurring_task_id: int, day: date) -> RecurringException:
    """Cancel one occurrence."""
    rule, _ = _rule_and_occurrence(conn, user_id, recurring_task_id, day)
    return exceptions_data.upsert(conn, user_id, rule.id, day, "cancelled")


def apply_restore(conn: Connection, user_id: int, recurring_task_id: int, day: date) -> None:
    """Undo every exception of one occurrence: back to the rule."""
    rule, _ = _rule_and_occurrence(conn, user_id, recurring_task_id, day)
    exceptions_data.delete(conn, user_id, rule.id, day)


def apply_complete(conn: Connection, user_id: int, recurring_task_id: int, day: date, completed: bool = True) -> RecurringException | None:
    """Check one occurrence off, or undo that. A moved time is kept either
    way; a cancelled occurrence can't be completed."""
    rule, current = _rule_and_occurrence(conn, user_id, recurring_task_id, day)
    if current is not None and current.kind == "cancelled":
        raise ValueError("A cancelled occurrence can't be completed")

    start = current.new_start_time if current else None
    end = current.new_end_time if current else None

    if completed:
        return exceptions_data.upsert(conn, user_id, rule.id, day, "completed", start, end)
    if start is not None:
        return exceptions_data.upsert(conn, user_id, rule.id, day, "moved", start, end)
    exceptions_data.delete(conn, user_id, rule.id, day)
    return None


def apply_detach(
    conn: Connection,
    user_id: int,
    recurring_task_id: int,
    day: date,
    changes: TaskUpdate | None = None,
    timezone_name: str | None = None,
) -> Task:
    """Turn one occurrence into an ordinary one-off task, with ``changes``
    applied, and cancel its date in the series. For edits beyond time and
    completion (name, priority, project), which an exception can't hold."""
    rule, current = _rule_and_occurrence(conn, user_id, recurring_task_id, day)
    item = occurrence(rule, day, current)
    if item is None:
        raise ValueError("A cancelled occurrence can't be detached")

    [task] = task_data.create(conn, [TaskCreate(
        name=item.name, start_time=item.start_time, end_time=item.end_time,
        priority=item.priority, fixed=item.fixed, category=item.category,
        reminder_enabled=item.reminder_enabled, reminder_minutes_before=item.reminder_minutes_before,
    )], user_id)
    if item.completed:
        task = task_data.modify(conn, task.id, TaskUpdate(completed=True, fixed=task.fixed), user_id)
    if changes is not None and changes.model_dump(exclude_unset=True, exclude={"fixed"}):
        task = task_data.modify(conn, task.id, changes, user_id, timezone_name)
    exceptions_data.upsert(conn, user_id, rule.id, day, "cancelled")
    return task


def _occurrence_op(apply, conn, user_id, recurring_task_id, day, *args):
    """Run one apply_* in its own transaction and push the occurrence."""
    with conn:
        result = apply(conn, user_id, recurring_task_id, day, *args)
    _sync_reminders(conn, user_id)
    integration.push_occurrence(conn, user_id, recurring_task_id, day)
    return result


def _sync_reminders(conn, user_id) -> None:
    """Requeue the user's reminders after a committed change (see
    service.notifications; imported here because it imports this module)."""
    import service.notifications as notifications
    notifications.sync_after_commit(conn, user_id)


def move(conn, user_id, recurring_task_id, day, new_start, new_end):
    return _occurrence_op(apply_move, conn, user_id, recurring_task_id, day, new_start, new_end)


def cancel(conn, user_id, recurring_task_id, day):
    return _occurrence_op(apply_cancel, conn, user_id, recurring_task_id, day)


def restore(conn, user_id, recurring_task_id, day):
    return _occurrence_op(apply_restore, conn, user_id, recurring_task_id, day)


def complete(conn, user_id, recurring_task_id, day, completed=True):
    return _occurrence_op(apply_complete, conn, user_id, recurring_task_id, day, completed)


def detach(conn, user_id, recurring_task_id, day, changes=None, timezone_name=None) -> Task:
    task = _occurrence_op(apply_detach, conn, user_id, recurring_task_id, day, changes, timezone_name)
    integration.push_task(conn, user_id, task)
    return task


# --- one-time migration to recurring Google events --------------------------

def migrate_google() -> dict[str, int]:
    """Run at startup: delete the per-occurrence Google events left from
    before occurrences were expanded on read, and push every recurring task
    that has no Google event yet as one recurring event.

    Idempotent and best effort: what fails is retried on the next start.
    """
    conn = get_db()
    counts = {"deleted": 0, "pushed": 0}

    try:
        for user_id, event_id in recurring_google.get_cleanup(conn):
            integration.push_task_delete(conn, user_id, event_id)
            with conn:
                recurring_google.clear_cleanup(conn, user_id, event_id)
            counts["deleted"] += 1

        rows = conn.execute("""
            SELECT r.user_id, r.id FROM recurring_task r
            JOIN google_integration g ON g.user_id = r.user_id
            LEFT JOIN recurring_google_map m ON m.user_id = r.user_id AND m.recurring_task_id = r.id
            WHERE m.google_event_id IS NULL
        """).fetchall()
        for user_id, rule_id in rows:
            integration.push_series(conn, user_id, rule_id)
            counts["pushed"] += 1
    except Exception:
        logger.exception("Recurring Google migration failed; it runs again on the next start")
    finally:
        conn.close()

    logger.info("Recurring Google migration: %s", counts)
    return counts
