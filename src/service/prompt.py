from dataclasses import dataclass, field
from datetime import date, datetime
import logging
from typing import Literal

from data import Connection
from model.all_day import AllDayTask
from model.prompt import Prompt
from model.task import CalendarItem, RecurringTask

import data.recurring as recurring_data
import data.task as data
from validation.schedule import validate_proposal
from workflows.feedback_loop import generate_schedule
import service.all_day as all_day
import service.integration as integration
import service.recent_prompts as recent_prompts
import service.recurring as recurring

logger = logging.getLogger(__name__)


@dataclass
class Removed:
    """Something a prompt took off the schedule, as it was beforehand.

    ``kind``: "task" (deleted), "occurrence" (one occurrence cancelled),
    "series" (a recurring task ended) or "all_day" (an all-day item
    deleted). Tasks and occurrences have their old times; a series has its
    weekday (0 = Monday) instead; an all-day item its dates.
    """
    kind: Literal["task", "occurrence", "series", "all_day"]
    name: str
    category: str
    start_time: datetime | None = None
    end_time: datetime | None = None
    day_of_week: int | None = None
    start_date: date | None = None
    end_date: date | None = None


@dataclass
class PromptResult:
    """What a prompt changed, for the client.

    ``created``/``updated``: one-off tasks, and ``moved``: occurrences moved,
    as calendar items. ``new_series``/``changed_series``: recurring tasks
    created or changed (the rule in effect from today).
    ``all_day_created``/``all_day_updated``: all-day items. ``removed``: what
    was deleted, cancelled or ended. ``remembered``: lasting rules added to
    the user's routine notes.
    """
    created: list[CalendarItem] = field(default_factory=list)
    updated: list[CalendarItem] = field(default_factory=list)
    moved: list[CalendarItem] = field(default_factory=list)
    new_series: list[RecurringTask] = field(default_factory=list)
    changed_series: list[RecurringTask] = field(default_factory=list)
    removed: list[Removed] = field(default_factory=list)
    remembered: list[str] = field(default_factory=list)
    all_day_created: list[AllDayTask] = field(default_factory=list)
    all_day_updated: list [AllDayTask] = field(default_factory=list)

    @property
    def items(self) -> list[CalendarItem]:
        return [*self.created, *self.updated, *self.moved]

    @property
    def series(self) -> list[RecurringTask]:
        return [*self.new_series, *self.changed_series]


def _remember(conn: Connection, user_id: int, rules: list[str]) -> list[str]:
    """Append ``rules`` to the user's routine notes (inside the caller's
    transaction), skipping ones already there and any that no longer fit.
    Returns the rules added."""
    import data.profile as profile_data
    from error import Missing
    from model.profile import ROUTINE_MAX, ProfileUpdate

    if not rules:
        return []
    try:
        profile = profile_data.get(conn, user_id)
    except Missing:
        return []

    routine = (profile.routine or "").rstrip()
    present = routine.lower()
    added = []
    for rule in rules:
        rule = " ".join(rule.split())
        if not rule or rule.lower() in present:
            continue
        candidate = f"{routine}\n{rule}" if routine else rule
        if len(candidate) > ROUTINE_MAX:
            logger.warning("Routine notes full; not remembering %r for user %s", rule, user_id)
            continue
        routine = candidate
        present = routine.lower()
        added.append(rule)

    if added:
        profile_data.modify(conn, ProfileUpdate(routine=routine), user_id)
    return added


async def create(
    conn: Connection,
    prompt: Prompt,
    user_id: int,
    timezone: str | None = None,
    on_status = None,
    on_understood = None,
) -> PromptResult:
    """Turn a free-text request into persisted schedule changes.

    The agents decide what to do and never touch the database; this
    function is the only writer. Every agent call happens before the
    write transaction, so the connection holds no write lock while the
    models run.

    ``timezone`` is the user's own zone: the agents reason in it, and any
    timestamp that arrives without an offset is read as local time there.

    Raises ``Answered`` (nothing written) for a spoken question or "that's
    all" (``prompt.channel == "voice"``). Raises ``ClarificationNeeded`` (nothing written) when K. has to ask the
    user first; only when ``prompt.allow_clarification``. For an answer
    (``prompt.follow_up``) the original request and the answer together are
    the user's words the validator and reviewer check against.
    """
    follow_up = prompt.follow_up
    user_words = f"{follow_up.original_prompt}\n{follow_up.answer}" if follow_up else prompt.input

    # What K. understood, kept with the prompt for the next request.
    understood: list[str] = []

    async def note_understood(summary: str):
        understood.append(summary)
        if on_understood:
            await on_understood(summary)

    proposal = await generate_schedule(
        user_id=user_id,
        user_prompt=user_words,
        timezone=timezone,
        validate_proposal=validate_proposal,
        on_status = on_status,
        on_understood = note_understood,
        allow_clarification = prompt.allow_clarification,
        follow_up = follow_up,
        channel = prompt.channel,
    )

    if on_status:
        await on_status("completed")

    moved_occurrences = []
    cancelled_occurrences = []
    series_changes = []
    removed = []

    # One transaction: either the whole proposal lands or none of it does.
    # One-off tasks first, then all-day items, then single occurrences,
    # then whole series: a series split moves the exceptions written just
    # before to the new rule.
    with conn:
        created = data.create(conn, proposal.tasks, user_id, timezone)
        updated = [
            data.modify(conn, update.id, update, user_id, timezone)
            for update in proposal.updates
        ]
        # archive_task deletes the task and records it in xtasks, so Google
        # sync never imports its event again.
        deleted_events = []
        for delete in proposal.deletes:
            task = data.get_one(conn, delete.task_id, user_id)
            removed.append(Removed(kind="task", name=task.name, category=task.category,
                                   start_time=task.start_time, end_time=task.end_time))
            deleted_events.append(integration.archive_task(conn, user_id, delete.task_id))

        all_day_created = all_day.apply_create(conn, user_id, proposal.all_day_creates)
        all_day_updated = [
            all_day.apply_modify(conn, update.id, update.to_update(), user_id)
            for update in proposal.all_day_updates
        ]
        deleted_all_day_events = []
        for delete in proposal.all_day_deletes:
            gone, event_id = all_day.apply_delete(conn, delete.all_day_task_id, user_id)
            deleted_all_day_events.append(event_id)
            removed.append(Removed(kind="all_day", name=gone.name, category=gone.category,
                                   start_date=gone.start_date, end_date=gone.end_date))

        for move in proposal.occurrence_moves:
            recurring.apply_move(conn, user_id, move.recurring_task_id, move.occurrence_date,
                                 data.request_to_utc(move.new_start_time, _tz(timezone)),
                                 data.request_to_utc(move.new_end_time, _tz(timezone)))
            moved_occurrences.append((move.recurring_task_id, move.occurrence_date))
        for cancel in proposal.occurrence_cancels:
            before = _current_occurrence(conn, user_id, cancel.recurring_task_id, cancel.occurrence_date)
            recurring.apply_cancel(conn, user_id, cancel.recurring_task_id, cancel.occurrence_date)
            cancelled_occurrences.append((cancel.recurring_task_id, cancel.occurrence_date))
            if before is not None:
                removed.append(Removed(kind="occurrence", name=before.name, category=before.category,
                                       start_time=before.start_time, end_time=before.end_time))

        for delete in proposal.recurring_deletes:
            rule = recurring_data.get_one(conn, delete.recurring_task_id, user_id)
            series_changes.append(recurring.apply_delete(conn, delete.recurring_task_id, user_id))
            removed.append(Removed(kind="series", name=rule.title, category=rule.category,
                                   day_of_week=rule.day_of_week))
        changed_series = [
            recurring.apply_modify(conn, update.id, update.to_update(), user_id)
            for update in proposal.recurring_updates
        ]
        series_changes.extend(changed_series)
        new_series = recurring.create(conn, user_id, proposal.recurring_creates)
        remembered = _remember(conn, user_id, proposal.remember)

        moved = [
            item for rule_id, day in moved_occurrences
            if (item := _current_occurrence(conn, user_id, rule_id, day)) is not None
        ]

    # Reminders follow the committed plan (never the agents themselves).
    import service.notifications as notifications
    notifications.sync_after_commit(conn, user_id)

    # Mirror to Google after the commit; failures are logged, not raised.
    for task in [*created, *updated]:
        integration.push_task(conn, user_id, task)
    for event_id in deleted_events:
        integration.push_task_delete(conn, user_id, event_id)
    for rule_id, day in [*moved_occurrences, *cancelled_occurrences]:
        integration.push_occurrence(conn, user_id, rule_id, day)
    for change in series_changes:
        recurring.push_change(conn, user_id, change)
    for rule in new_series:
        integration.push_series(conn, user_id, rule.id)
    for item in [*all_day_created, *all_day_updated]:
        all_day.google.push(conn, user_id, item)
    for event_id in deleted_all_day_events:
        all_day.google.push_delete(conn, user_id, event_id)

    result = PromptResult(
        created=[*map(CalendarItem.from_task, created)],
        updated=[*map(CalendarItem.from_task, updated)],
        moved=[*map(CalendarItem.from_occurrence, moved)],
        new_series=new_series,
        changed_series=[change.rule for change in changed_series if change.rule is not None],
        removed=removed,
        remembered=remembered,
        all_day_created=all_day_created,
        all_day_updated=all_day_updated,
    )
    # So a follow-up ("make that 2 hours") can be read against what was done.
    recent_prompts.record(conn, user_id, user_words, understood[0] if understood else None, result, timezone)
    return result


def _tz(timezone_name):
    from helper.time import resolve_timezone
    return resolve_timezone(timezone_name)


def _current_occurrence(conn, user_id, rule_id, day):
    """The occurrence as it is now, if its series still has it."""
    import data.recurring as recurring_data
    from error import Missing
    try:
        rule = recurring_data.get_one(conn, rule_id, user_id)
        return recurring.get_occurrence(conn, user_id, rule, day)
    except Missing:
        return None
