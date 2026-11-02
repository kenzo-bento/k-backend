"""Deterministic hard-constraint checks for a proposed schedule.

The scheduling agent proposes; this module decides -- with no model call
and no randomness -- whether a proposal is allowed to continue. A proposal
that double-books the user, or moves a task the user pinned to a fixed
time, is rejected and fed back to the agents instead of being written.

These are the same rules the scheduler sees through the
``validate_schedule`` tool, applied to a ``ScheduleProposal`` rather than
to raw JSON arguments. Keep the two in step.

Times are read the way the writer reads them: stored rows are UTC, and a
proposal's offset-less times are the user's local wall clock. Both go
through ``data.task`` so the validator and the writer cannot disagree.
"""

from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel, Field

from data import get_db
from data.task import get_all, request_to_utc, stored_to_utc
from helper.time import resolve_timezone
from schemas.schedule import ScheduleProposal


class ValidationResult(BaseModel):
    """Outcome of validating one proposal."""

    valid: bool
    issues: list[str] = Field(default_factory=list)


@dataclass
class Slot:
    """A task's time range as UTC instants, plus what the checks need."""

    label: str
    start: datetime
    end: datetime
    fixed: bool
    completed: bool = False

    def overlaps(self, other: "Slot") -> bool:
        # Back-to-back tasks (one ends exactly when the next starts) are fine.
        return self.start < other.end and self.end > other.start

    @property
    def kind(self) -> str:
        return "fixed commitment" if self.fixed else "task"


async def validate_proposal(
    *,
    user_id: int,
    proposal: ScheduleProposal,
    timezone: str | None = None,
) -> ValidationResult:
    """Check ``proposal`` against the user's hard constraints.

    ``valid`` is True only when nothing overlaps and no fixed commitment
    is moved. Every problem is named in ``issues`` so the agents can fix
    it on the next attempt. This reads the database but never writes.

    ``timezone`` is the user's zone, used to resolve any proposal time that
    arrives without an offset.
    """
    tz = resolve_timezone(timezone)
    issues: list[str] = []

    conn = get_db()
    try:
        stored = get_all(conn, user_id)
    finally:
        conn.close()

    # The user's tasks as they will be once the proposal's updates land.
    existing = {
        task.id: Slot(
            label=f"task {task.id}",
            start=stored_to_utc(task.start_time),
            end=stored_to_utc(task.end_time),
            fixed=task.fixed,
            completed=task.completed,
        )
        for task in stored
    }

    moved: list[int] = []  # ids of updated tasks, in proposal order

    for update in proposal.updates:
        slot = existing.get(update.id)
        if slot is None:
            issues.append(f"update targets unknown task id {update.id}")
            continue
        if update.id in moved:
            issues.append(f"multiple updates target task {update.id}")
        else:
            moved.append(update.id)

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

    active = {task_id: slot for task_id, slot in existing.items() if not slot.completed}

    new = [
        Slot(
            label=f"new task[{index}] ({task.name})",
            start=request_to_utc(task.start_time, tz),
            end=request_to_utc(task.end_time, tz),
            fixed=task.fixed,
        )
        for index, task in enumerate(proposal.tasks)
    ]

    # New tasks against the user's tasks after updates.
    for slot in new:
        for other_id, other in active.items():
            if slot.overlaps(other):
                issues.append(f"{slot.label} overlaps {other.kind} {other_id}")

    # New tasks against each other.
    for i, slot in enumerate(new):
        for j in range(i + 1, len(new)):
            if slot.overlaps(new[j]):
                issues.append(f"new task[{i}] overlaps new task[{j}]")

    # Moved tasks against every other task. Each colliding pair is reported
    # once, even when both tasks in it were moved.
    reported: set[frozenset[int]] = set()

    for task_id in moved:
        slot = active.get(task_id)
        if slot is None:
            continue
        for other_id, other in active.items():
            pair = frozenset((task_id, other_id))
            if other_id == task_id or pair in reported or not slot.overlaps(other):
                continue
            reported.add(pair)
            issues.append(f"task {task_id} would overlap {other.kind} {other_id}")

    return ValidationResult(valid=not issues, issues=issues)
