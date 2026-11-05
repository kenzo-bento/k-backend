from dataclasses import dataclass, field
import logging

from data import Connection
from model.prompt import Prompt
from model.task import CalendarItem, RecurringTask

import data.task as data
from validation.schedule import validate_proposal
from workflows.feedback_loop import generate_schedule
import service.integration as integration
import service.recurring as recurring

logger = logging.getLogger(__name__)


@dataclass
class PromptResult:
    """What a prompt changed, for the client.

    ``items``: tasks created or updated, and occurrences moved, as calendar
    items. ``series``: recurring tasks created or changed (the rule in
    effect from today). Deletions and cancellations aren't listed.
    ``remembered``: lasting rules added to the user's routine notes.
    """
    items: list[CalendarItem] = field(default_factory=list)
    series: list[RecurringTask] = field(default_factory=list)
    remembered: list[str] = field(default_factory=list)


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
) -> PromptResult:
    """Turn a free-text request into persisted schedule changes.

    The agents decide what to do and never touch the database; this
    function is the only writer. Every agent call happens before the
    write transaction, so the connection holds no write lock while the
    models run.

    ``timezone`` is the user's own zone: the agents reason in it, and any
    timestamp that arrives without an offset is read as local time there.
    """
    proposal = await generate_schedule(
        user_id=user_id,
        user_prompt=prompt.input,
        timezone=timezone,
        validate_proposal=validate_proposal,
        on_status = on_status,
    )

    if on_status:
        await on_status("completed")

    touched_occurrences = []
    series_changes = []

    # One transaction: either the whole proposal lands or none of it does.
    # One-off tasks first, then single occurrences, then whole series: a
    # series split moves the exceptions written just before to the new rule.
    with conn:
        created = data.create(conn, proposal.tasks, user_id, timezone)
        updated = [
            data.modify(conn, update.id, update, user_id, timezone)
            for update in proposal.updates
        ]
        # archive_task deletes the task and records it in xtasks, so Google
        # sync never imports its event again.
        deleted_events = [
            integration.archive_task(conn, user_id, delete.task_id)
            for delete in proposal.deletes
        ]

        for move in proposal.occurrence_moves:
            recurring.apply_move(conn, user_id, move.recurring_task_id, move.occurrence_date,
                                 data.request_to_utc(move.new_start_time, _tz(timezone)),
                                 data.request_to_utc(move.new_end_time, _tz(timezone)))
            touched_occurrences.append((move.recurring_task_id, move.occurrence_date))
        for cancel in proposal.occurrence_cancels:
            recurring.apply_cancel(conn, user_id, cancel.recurring_task_id, cancel.occurrence_date)
            touched_occurrences.append((cancel.recurring_task_id, cancel.occurrence_date))

        for delete in proposal.recurring_deletes:
            series_changes.append(recurring.apply_delete(conn, delete.recurring_task_id, user_id))
        for update in proposal.recurring_updates:
            series_changes.append(recurring.apply_modify(conn, update.id, update.to_update(), user_id))
        new_series = recurring.create(conn, user_id, proposal.recurring_creates)
        remembered = _remember(conn, user_id, proposal.remember)

        moved = [
            item for rule_id, day in touched_occurrences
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
    for rule_id, day in touched_occurrences:
        integration.push_occurrence(conn, user_id, rule_id, day)
    for change in series_changes:
        recurring.push_change(conn, user_id, change)
    for rule in new_series:
        integration.push_series(conn, user_id, rule.id)

    return PromptResult(
        remembered=remembered,
        items=[*map(CalendarItem.from_task, [*created, *updated]),
               *map(CalendarItem.from_occurrence, moved)],
        series=[*new_series, *(change.rule for change in series_changes if change.rule is not None)],
    )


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
