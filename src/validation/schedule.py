"""Deterministic hard-constraint checks for a proposed schedule.

The scheduling agent proposes; this module decides -- with no model call
and no randomness -- whether a proposal is allowed to continue. The
overlap check is the gate: a proposal that double-books the user, or that
moves a task the user pinned to a fixed time, is rejected and fed back to
the agents instead of being reviewed or written.

These are the same overlap rules the scheduler sees through the
``validate_schedule`` tool, applied to a ``ScheduleProposal`` object
rather than to raw JSON arguments. Keep the two in step.

Times are read the way the writer will read them: stored rows are UTC, and a
proposal's times are the user's local wall clock. A validator that disagreed
with the writer would wave through a proposal the writer then stores
differently, so both go through ``data.task``.
"""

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


def _overlaps(
    a_start: datetime,
    a_end: datetime,
    b_start: datetime,
    b_end: datetime,
) -> bool:
    return a_start < b_end and a_end > b_start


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
        existing = get_all(conn, user_id)
    finally:
        conn.close()

    # Working copy of the user's tasks, with the proposal's updates applied.
    rows = {
        task.id: {
            "id": task.id,
            "name": task.name,
            "start": stored_to_utc(task.start_time),
            "end": stored_to_utc(task.end_time),
            "completed": task.completed,
            "fixed": task.fixed,
        }
        for task in existing
    }

    touched: set[int] = set()

    for update in proposal.updates:
        row = rows.get(update.id)

        if row is None:
            issues.append(f"update targets unknown task id {update.id}")
            continue

        if update.id in touched:
            issues.append(f"multiple updates target task {update.id}")

        touched.add(update.id)

        was_fixed = row["fixed"]
        previous_start, previous_end = row["start"], row["end"]

        if update.start_time is not None:
            row["start"] = request_to_utc(update.start_time, tz)
        if update.end_time is not None:
            row["end"] = request_to_utc(update.end_time, tz)
        if update.completed is not None:
            row["completed"] = update.completed

        if row["end"] <= row["start"]:
            issues.append(f"task {update.id} would end at or before it starts")

        # A fixed task stays at the time the user asked for; an update may
        # not un-fix it in order to move it either.
        if (
            was_fixed or update.fixed
        ) and (
            row["start"] != previous_start or row["end"] != previous_end
        ):
            issues.append(
                f"task {update.id} is fixed and must keep the time the "
                "user asked for"
            )

    busy = [
        (row["start"], row["end"], row["id"], row["fixed"])
        for row in rows.values()
        if not row["completed"]
    ]

    # Each new task against the user's tasks as they will be after updates.
    for index, task in enumerate(proposal.tasks):
        start = request_to_utc(task.start_time, tz)
        end = request_to_utc(task.end_time, tz)
        label = f"new task[{index}] ({task.name})"

        for busy_start, busy_end, busy_id, busy_fixed in busy:
            if _overlaps(start, end, busy_start, busy_end):
                kind = "fixed commitment" if busy_fixed else "task"
                issues.append(f"{label} overlaps {kind} {busy_id}")

    # New tasks against each other.
    for i in range(len(proposal.tasks)):
        for j in range(i + 1, len(proposal.tasks)):
            if _overlaps(
                request_to_utc(proposal.tasks[i].start_time, tz),
                request_to_utc(proposal.tasks[i].end_time, tz),
                request_to_utc(proposal.tasks[j].start_time, tz),
                request_to_utc(proposal.tasks[j].end_time, tz),
            ):
                issues.append(f"new task[{i}] overlaps new task[{j}]")

    # An update can move a task into another task.
    for task_id in touched:
        row = rows[task_id]

        if row["completed"]:
            continue

        for other in rows.values():
            if other["id"] == task_id or other["completed"]:
                continue

            if _overlaps(row["start"], row["end"], other["start"], other["end"]):
                kind = "fixed commitment" if other["fixed"] else "task"
                issues.append(
                    f"task {task_id} would overlap {kind} {other['id']}"
                )

    return ValidationResult(valid=not issues, issues=issues)
