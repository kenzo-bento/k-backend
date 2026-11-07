"""Deterministic hard-constraint checks for a proposed schedule.

The scheduling agents propose; this module decides -- with no model call
and no randomness -- whether a proposal is allowed to continue. A proposal
that double-books the user, moves a task the user pinned to a fixed time,
moves or cancels an occurrence of a fixed series without the user asking,
or creates a task or moves one into the past, is rejected and fed back to
the agents instead of being written.

All-day tasks never block time, so they take no part in the overlap
checks. Their changes are checked on their own (``_all_day_issues``): real
ids, dates in order and not over before today, and no change to the dates
of a fixed one (or its removal) unless the user asked for it.

It builds the user's schedule as it will be after the proposal -- stored
tasks, plus recurring occurrences expanded from their rules and exceptions
(``service.recurring.expand_rules``), with every change applied -- and
checks each item the proposal places (new tasks, moved tasks, moved
occurrences, occurrences of new or re-timed series) against everything
else that still blocks time. Occurrences aren't stored, so they are
expanded for the window the check needs: from now to at least
``SERIES_WINDOW`` ahead, or to the furthest item the proposal places.

Times are read the way the writer reads them: stored rows are UTC, and a
proposal's offset-less times are the user's local wall clock. Both go
through ``data.task`` so the validator and the writer cannot disagree.
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone

from typing import Literal

from pydantic import BaseModel, Field, ValidationError

import data.all_day as all_day_data
import data.exceptions as exceptions_data
import data.recurring as recurring_data
from data import get_db
from data.task import get_all, request_to_utc, stored_to_utc
from helper.time import resolve_timezone
from model.task import RecurringException, RecurringTask
from schemas.schedule import ScheduleProposal
from service.recurring import TIMING_FIELDS, expand_rules, is_occurrence_date, occurrence

# How far ahead new and re-timed series are checked, at least.
SERIES_WINDOW = timedelta(weeks=8)

# New and moved tasks may not start before now. The agents take a while to
# answer, so "now" in a proposal can be a few minutes old by the time it is
# checked; a task starting within this much of now still counts as now.
PAST_GRACE = timedelta(minutes=5)


class Displaced(BaseModel):
    """A flexible item a fixed item in the proposal now overlaps.

    It isn't a dead end: K. can move it out of the way
    (workflows.scheduling_workflow.repair_displacements). ``kind`` is
    ``"task"`` for a stored task (``task_id``) or ``"occurrence"`` for one
    occurrence of a flexible series (``recurring_task_id`` and
    ``occurrence_date``). ``start``/``end`` are where it is now, in UTC;
    ``blocked_by`` names the fixed item that takes its time.
    """

    kind: Literal["task", "occurrence"]
    name: str
    start: datetime
    end: datetime
    blocked_by: str
    task_id: int | None = None
    recurring_task_id: int | None = None
    occurrence_date: date | None = None


class ValidationResult(BaseModel):
    """Outcome of validating one proposal.

    ``issues`` are for the agents. ``conflicts`` say the same overlaps (and
    tasks placed in the past) in the user's words ("Lab overlaps BIO 201 on Tue Nov 10"), for when K.
    has to tell the user it couldn't make a plan. ``displaced`` lists the
    flexible items fixed ones push out of the way.
    """

    valid: bool
    issues: list[str] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    displaced: list[Displaced] = Field(default_factory=list)


@dataclass(eq=False)
class Slot:
    """An item's time range as UTC instants, plus what the checks need.

    ``label`` names it in issues and ``name`` in the user's words.
    ``task_id`` is set for stored tasks; ``rule_id`` and ``occurrence_date``
    for occurrences of a stored series.
    """

    label: str
    start: datetime
    end: datetime
    fixed: bool
    completed: bool = False
    task_id: int | None = None
    name: str = field(default="")
    rule_id: int | None = None
    occurrence_date: date | None = None

    def overlaps(self, other: "Slot") -> bool:
        # Back-to-back items (one ends exactly when the next starts) are fine.
        return self.start < other.end and self.end > other.start

    def described(self) -> str:
        """How the slot reads as the object of "overlaps ..."."""
        if self.task_id is not None:
            return f"{'fixed commitment' if self.fixed else 'task'} {self.task_id}"
        return self.label


def quoted_in(source_text: str | None, user_prompt: str | None) -> bool:
    """Whether ``source_text`` is a real quote from the user's message,
    ignoring case, whitespace and quote marks."""
    def normal(text: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[\"'“”‘’]", "", text)).strip().lower()

    if not source_text or not user_prompt:
        return False
    quote = normal(source_text)
    return len(quote) >= 3 and quote in normal(user_prompt)


async def validate_proposal(
    *,
    user_id: int,
    proposal: ScheduleProposal,
    timezone: str | None = None,
    user_prompt: str | None = None,
) -> ValidationResult:
    """Check ``proposal`` against the user's hard constraints.

    ``valid`` is True only when nothing overlaps, no fixed task is moved,
    no fixed occurrence is moved or cancelled unless the user asked for it
    (quoted from ``user_prompt``), and no new or moved task starts in the
    past (``PAST_GRACE`` allowed). Every problem is named in
    ``issues`` so the agents can fix it on the next attempt. This reads the
    database but never writes.

    ``timezone`` is the user's zone, used to resolve any proposal time that
    arrives without an offset.
    """
    tz = resolve_timezone(timezone)
    issues: list[str] = []
    # The same problems in the user's words (see ValidationResult.conflicts).
    conflicts: list[str] = []
    now = datetime.now(dt_timezone.utc)
    earliest = now - PAST_GRACE

    updated_ids = {update.id for update in proposal.updates}
    deleted_ids = {delete.task_id for delete in proposal.deletes}
    rule_update_ids = [update.id for update in proposal.recurring_updates]
    rule_delete_ids = [delete.recurring_task_id for delete in proposal.recurring_deletes]
    op_keys = [(op.recurring_task_id, op.occurrence_date)
               for op in [*proposal.occurrence_moves, *proposal.occurrence_cancels]]

    # The window to expand occurrences over: far enough for every item the
    # proposal places.
    window_end = max([
        now + SERIES_WINDOW,
        *(request_to_utc(task.end_time, tz) for task in proposal.tasks),
        *(request_to_utc(update.end_time, tz) for update in proposal.updates if update.end_time),
        *(request_to_utc(move.new_end_time, tz) for move in proposal.occurrence_moves),
    ])
    first = now.date() - timedelta(days=1)
    last = window_end.date() + timedelta(days=1)

    conn = get_db()
    try:
        stored = get_all(conn, user_id)
        stored_all_day = {task.id: task for task in all_day_data.get_all(conn, user_id)}
        rules = {rule.id: rule for rule in recurring_data.get_all(conn, user_id)}
        exceptions = exceptions_data.get_in_range(conn, user_id, first, last, now, window_end)
        # The current exception of each occurrence the proposal touches,
        # which may lie outside the window.
        op_exceptions = {
            key: exceptions_data.get_one(conn, user_id, *key)
            for key in op_keys if key[0] in rules
        }
    finally:
        conn.close()

    # --- references --------------------------------------------------------

    stored_ids = {task.id for task in stored}
    for task_id in sorted(deleted_ids - stored_ids):
        issues.append(f"delete targets unknown task id {task_id}")
    for task_id in sorted(deleted_ids & updated_ids):
        issues.append(f"task {task_id} is both updated and deleted")

    issues += _recurring_issues(proposal, set(rules), rule_update_ids, rule_delete_ids)

    all_day_issues, all_day_conflicts = _all_day_issues(
        proposal, stored_all_day, datetime.now(tz).date(), user_prompt,
    )
    issues += all_day_issues
    conflicts += all_day_conflicts

    # --- stored tasks, after deletes and updates -----------------------------

    existing = {
        task.id: Slot(
            label=f"task {task.id}",
            start=stored_to_utc(task.start_time),
            end=stored_to_utc(task.end_time),
            fixed=task.fixed,
            completed=task.completed,
            task_id=task.id,
            name=task.name,
        )
        for task in stored
        if task.id not in deleted_ids
    }

    moved_tasks: list[int] = []

    for update in proposal.updates:
        if update.id in deleted_ids:
            continue  # reported above
        slot = existing.get(update.id)
        if slot is None:
            issues.append(f"update targets unknown task id {update.id}")
            continue
        if update.id in moved_tasks:
            issues.append(f"multiple updates target task {update.id}")
            continue
        moved_tasks.append(update.id)

        was_fixed = slot.fixed
        old_times = (slot.start, slot.end)

        if update.start_time is not None:
            slot.start = request_to_utc(update.start_time, tz)
        if update.end_time is not None:
            slot.end = request_to_utc(update.end_time, tz)
        if update.completed is not None:
            slot.completed = update.completed
        slot.fixed = update.fixed

        if slot.end <= slot.start:
            issues.append(f"task {update.id} would end at or before it starts")

        # A fixed task stays at the time the user asked for, and an update
        # may not un-fix it in order to move it either.
        if (was_fixed or slot.fixed) and (slot.start, slot.end) != old_times:
            issues.append(
                f"task {update.id} is fixed and must keep the time the user asked for"
            )

        # A task may not be moved into the past. An update that leaves the
        # times as they were (marking a past task done, say) is fine: agents
        # often send every field.
        if (slot.start, slot.end) != old_times and slot.start < earliest:
            issues.append(
                f"task {update.id} would start in the past ({_local(slot.start, tz)}); "
                "move it to a time from now on"
            )
            conflicts.append(f"{slot.name or f'task {update.id}'} would be moved into the past")

    # --- recurring occurrences, after series changes ------------------------

    deleted_rules = set(rule_delete_ids)
    changed = _changed_rules(proposal, rules, deleted_rules)  # id -> rule after the update
    retimed = {
        rule_id for rule_id, rule in changed.items()
        if any(getattr(rule, f) != getattr(rules[rule_id], f) for f in TIMING_FIELDS)
    }

    def current_rule(rule_id: int) -> RecurringTask | None:
        if rule_id in deleted_rules:
            return None
        return changed.get(rule_id, rules.get(rule_id))

    def exceptions_for(rule: RecurringTask, rule_id: int) -> list[RecurringException]:
        # A series change keeps an exception only while its date is still
        # an occurrence of the series (service.recurring.apply_modify).
        return [e for e in exceptions
                if e.recurring_task_id == rule_id and is_occurrence_date(rule, e.occurrence_date)]

    occurrences: dict[tuple[int, date], Slot] = {}
    for rule_id in rules:
        rule = current_rule(rule_id)
        if rule is None:
            continue
        for item in expand_rules([rule], exceptions_for(rule, rule_id), now, window_end):
            occurrences[(rule_id, item.occurrence_date)] = Slot(
                label=f"occurrence of recurring task {rule_id} ({rule.title}) on {item.occurrence_date.isoformat()}",
                start=item.start_time, end=item.end_time, fixed=rule.fixed, completed=item.completed,
                name=rule.title, rule_id=rule_id, occurrence_date=item.occurrence_date,
            )

    # Items the proposal places, in order, with how each reads as a subject.
    placed: list[tuple[Slot, str]] = []

    # --- single-occurrence moves and cancels --------------------------------

    seen_ops: set[tuple[int, date]] = set()

    past_tense = {"move": "moved", "cancel": "cancelled"}

    def check_op(op, verb: str) -> RecurringTask | None:
        key = (op.recurring_task_id, op.occurrence_date)
        label = f"occurrence of recurring task {key[0]} on {key[1].isoformat()}"
        if key[0] not in rules:
            issues.append(f"{verb} targets unknown recurring task id {key[0]}")
            return None
        rule = current_rule(key[0])
        if rule is None:
            issues.append(f"recurring task {key[0]} is deleted; don't also {verb} its occurrences")
            return None
        if not is_occurrence_date(rule, key[1]):
            issues.append(f"recurring task {key[0]} has no occurrence on {key[1].isoformat()}")
            return None
        if key in seen_ops:
            issues.append(f"{label} is moved or cancelled more than once")
            return None
        seen_ops.add(key)
        if rule.fixed and not (op.user_requested and quoted_in(op.source_text, user_prompt)):
            issues.append(
                f"{label} belongs to a fixed series and can only be {past_tense[verb]} when the user "
                "asked for it: set user_requested and quote the user's words in source_text"
            )
        return rule

    for move in proposal.occurrence_moves:
        rule = check_op(move, "move")
        if rule is None:
            continue
        key = (move.recurring_task_id, move.occurrence_date)
        current = occurrence(rule, key[1], op_exceptions.get(key))
        if current is None:
            issues.append(f"occurrence of recurring task {key[0]} on {key[1].isoformat()} is cancelled; it can't be moved")
            continue
        slot = Slot(
            label=f"occurrence of recurring task {key[0]} ({rule.title}) on {key[1].isoformat()}",
            start=request_to_utc(move.new_start_time, tz),
            end=request_to_utc(move.new_end_time, tz),
            fixed=rule.fixed,
            completed=current.completed,
            name=rule.title,
            rule_id=key[0],
            occurrence_date=key[1],
        )
        occurrences[key] = slot
        placed.append((slot, f"moved {slot.label}"))

    for cancel in proposal.occurrence_cancels:
        if check_op(cancel, "cancel") is not None:
            occurrences.pop((cancel.recurring_task_id, cancel.occurrence_date), None)

    # --- new tasks, moved tasks and new series ------------------------------

    for index, task in enumerate(proposal.tasks):
        slot = Slot(
            label=f"new task[{index}] ({task.name})",
            start=request_to_utc(task.start_time, tz),
            end=request_to_utc(task.end_time, tz),
            fixed=task.fixed,
            name=task.name,
        )
        if slot.start < earliest:
            issues.append(
                f"{slot.label} starts in the past ({_local(slot.start, tz)}); "
                "schedule it from now on"
            )
            conflicts.append(f"{task.name} would be in the past")
        placed.append((slot, slot.label))

    for task_id in moved_tasks:
        placed.append((existing[task_id], f"task {task_id}"))

    # Occurrences of re-timed series land at new times; check them as placed.
    for (rule_id, day), slot in occurrences.items():
        if rule_id in retimed and (rule_id, day) not in seen_ops:
            placed.append((slot, slot.label))

    for index, create in enumerate(proposal.recurring_creates):
        rule = RecurringTask(id=0, **create.model_dump())
        for item in expand_rules([rule], [], now, window_end):
            slot = Slot(
                label=f"recurring_creates[{index}] ({create.title}) occurrence on {item.occurrence_date.isoformat()}",
                start=item.start_time, end=item.end_time, fixed=rule.fixed, name=create.title,
            )
            placed.append((slot, slot.label))

    # --- overlaps -----------------------------------------------------------

    placed = [(slot, subject) for slot, subject in placed if not slot.completed]
    order = {id(slot): index for index, (slot, _) in enumerate(placed)}
    blocking = [slot for slot in [*existing.values(), *occurrences.values()] if not slot.completed]
    blocking += [slot for slot, _ in placed if id(slot) not in {id(b) for b in blocking}]

    displaced: dict[tuple, Displaced] = {}

    for index, (slot, subject) in enumerate(placed):
        for other in blocking:
            if other is slot or not slot.overlaps(other):
                continue
            # A pair of placed items is reported once, by the earlier one.
            if order.get(id(other), len(placed)) < index:
                continue
            # A fixed item the proposal places over something flexible the
            # proposal leaves where it is: move the flexible one.
            movable = _displaceable(slot, other, order)
            issues.append(_overlap_message(slot, subject, other, movable))
            conflicts.append(_conflict_text(slot, other, tz))
            if movable:
                item = _displaced(other, slot)
                key = (item.kind, item.task_id, item.recurring_task_id, item.occurrence_date)
                displaced.setdefault(key, item)

    return ValidationResult(
        valid=not issues,
        issues=issues,
        conflicts=list(dict.fromkeys(conflicts)),
        displaced=list(displaced.values()),
    )


def _displaceable(slot: Slot, other: Slot, order: dict[int, int]) -> bool:
    """Whether ``other`` can be moved out of ``slot``'s way: ``slot`` is
    fixed, and ``other`` is a flexible stored task or occurrence that the
    proposal doesn't already place itself."""
    return (
        slot.fixed
        and not other.fixed
        and id(other) not in order
        and (other.task_id is not None or other.rule_id is not None)
    )


def _displaced(other: Slot, by: Slot) -> Displaced:
    if other.task_id is not None:
        return Displaced(kind="task", task_id=other.task_id, name=other.name,
                         start=other.start, end=other.end, blocked_by=by.name)
    return Displaced(kind="occurrence", recurring_task_id=other.rule_id,
                     occurrence_date=other.occurrence_date, name=other.name,
                     start=other.start, end=other.end, blocked_by=by.name)


def _overlap_message(slot: Slot, subject: str, other: Slot, movable: bool = False) -> str:
    if subject.startswith("new task[") and other.label.startswith("new task["):
        message = f"{subject.split(' (')[0]} overlaps {other.label.split(' (')[0]}"
    elif slot.task_id is not None:
        message = f"{subject} would overlap {other.described()}"
    else:
        message = f"{subject} overlaps {other.described()}"
    if movable:
        # Say who fixes it: the fixed item keeps its time.
        target = f"task {other.task_id}" if other.task_id is not None else "that occurrence"
        message += f"; it is flexible, so move {target} out of the way instead"
    return message


def _local(moment: datetime, tz) -> str:
    """A UTC instant as the user's wall clock: ``2026-11-03 09:00``."""
    return f"{moment.astimezone(tz):%Y-%m-%d %H:%M}"


def _conflict_text(slot: Slot, other: Slot, tz) -> str:
    """The overlap in the user's words: "Lab overlaps BIO 201 on Tue Nov 10"."""
    day = slot.start.astimezone(tz)
    when = f"{day:%a %b} {day.day}"
    return f"{slot.name or 'a new item'} overlaps {other.name or 'another item'} on {when}"


def _changed_rules(
    proposal: ScheduleProposal,
    rules: dict[int, RecurringTask],
    deleted_rule_ids: set[int],
) -> dict[int, RecurringTask]:
    """The proposal's updated rules, by id, as they'll be after the update.

    Updates to unknown or deleted rules, and ones that make the rule
    invalid, are left out; they are reported or rejected elsewhere. Only the
    first update to a rule counts: a second one is already reported.
    """
    changed: dict[int, RecurringTask] = {}

    for update in proposal.recurring_updates:
        current = rules.get(update.id)
        if current is None or update.id in deleted_rule_ids or update.id in changed:
            continue
        changes = update.to_update().model_dump(exclude_unset=True)
        try:
            changed[update.id] = RecurringTask(**{**current.model_dump(), **changes})
        except ValidationError:
            continue

    return changed


def _recurring_issues(
    proposal: ScheduleProposal,
    rule_ids: set[int],
    rule_update_ids: list[int],
    rule_delete_ids: list[int],
) -> list[str]:
    """Problems with the proposal's recurring task updates and deletes: ids
    that aren't the user's, a rule targeted twice, and empty updates."""
    issues = []

    for rule_id in rule_update_ids + rule_delete_ids:
        if rule_id not in rule_ids:
            issues.append(f"targets unknown recurring task id {rule_id}")

    for rule_id in sorted(set(rule_update_ids) & set(rule_delete_ids)):
        issues.append(f"recurring task {rule_id} is both updated and deleted")

    for rule_id in sorted({i for i in rule_update_ids if rule_update_ids.count(i) > 1}):
        issues.append(f"multiple updates target recurring task {rule_id}")
    for rule_id in sorted({i for i in rule_delete_ids if rule_delete_ids.count(i) > 1}):
        issues.append(f"recurring task {rule_id} is deleted more than once")

    for update in proposal.recurring_updates:
        if not update.to_update().model_fields_set:
            issues.append(f"update to recurring task {update.id} changes nothing")

    return issues


def _all_day_issues(
    proposal: ScheduleProposal,
    stored: dict,
    today: date,
    user_prompt: str | None,
) -> tuple[list[str], list[str]]:
    """Problems with the proposal's all-day changes, as (issues, conflicts).

    ``stored`` is the user's all-day tasks by id; ``today`` is the date in
    the user's zone. An item may not be over before today, though one that
    started earlier and runs into today is fine.
    """
    issues: list[str] = []
    conflicts: list[str] = []

    def asked(op) -> bool:
        return op.user_requested and quoted_in(op.source_text, user_prompt)

    for index, create in enumerate(proposal.all_day_creates):
        if create.end_date < today:
            issues.append(
                f"all_day_creates[{index}] ({create.name}) ends before today ({today.isoformat()}); "
                "use a date from today on"
            )
            conflicts.append(f"{create.name} would be in the past")

    deleted = [delete.all_day_task_id for delete in proposal.all_day_deletes]
    updated = [update.id for update in proposal.all_day_updates]
    for task_id in sorted(set(deleted) & set(updated)):
        issues.append(f"all-day task {task_id} is both updated and deleted")

    seen: set[int] = set()
    for update in proposal.all_day_updates:
        task = stored.get(update.id)
        if task is None:
            issues.append(f"update targets unknown all-day task id {update.id}")
            continue
        if update.id in seen:
            issues.append(f"multiple updates target all-day task {update.id}")
            continue
        seen.add(update.id)

        start = update.start_date or task.start_date
        end = update.end_date or task.end_date
        if end < start:
            issues.append(f"all-day task {update.id} would end before it starts")
        moved = (start, end) != (task.start_date, task.end_date)
        if moved and end < today:
            issues.append(f"all-day task {update.id} would be moved into the past")
            conflicts.append(f"{task.name} would be moved into the past")
        if moved and task.fixed and not asked(update):
            issues.append(
                f"all-day task {update.id} ({task.name}) is fixed; its dates can only change when the "
                "user asked for it: set user_requested and quote the user's words in source_text"
            )

    for task_id in sorted(set(d for d in deleted if deleted.count(d) > 1)):
        issues.append(f"all-day task {task_id} is deleted more than once")
    for delete in proposal.all_day_deletes:
        task = stored.get(delete.all_day_task_id)
        if task is None:
            issues.append(f"delete targets unknown all-day task id {delete.all_day_task_id}")
        elif task.fixed and not asked(delete):
            issues.append(
                f"all-day task {task.id} ({task.name}) is fixed and can only be removed when the user "
                "asked for it: set user_requested and quote the user's words in source_text"
            )

    return issues, conflicts
