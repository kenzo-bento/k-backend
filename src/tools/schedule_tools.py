"""Deterministic scheduling tools for the scheduler and reviewer agents.

Stored task times are UTC. Proposed times without an offset are the user's
local wall clock, read in the timezone from ``AgentContext``. Everything is
compared as UTC instants internally and reported back in the user's zone.

Recurring occurrences aren't stored; each tool expands them for the window
it looks at (``service.recurring.expand``), so they block time like tasks.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from langchain.tools import ToolRuntime, tool
from pydantic import BaseModel, ValidationError

from agents.factory import AgentContext
from data import get_db
from data.task import get_all, request_to_utc, stored_to_utc
from helper.time import utc_offset_label
from model.task import InternalTaskUpdate, Occurrence, Task, TaskCreate


# Priority uses a 1-5 scale where 5 is the highest priority.
PRIORITY_MIN = 1
PRIORITY_MAX = 5

M = TypeVar("M", bound=BaseModel)


@dataclass
class Slot:
    """A task's or occurrence's working state as UTC instants."""

    id: int | None  # None for a proposed new task or an occurrence
    name: str
    start: datetime
    end: datetime
    completed: bool
    priority: int
    fixed: bool
    category: str

    @classmethod
    def from_task(cls, task: Task) -> "Slot":
        return cls(
            id=task.id,
            name=task.name,
            start=stored_to_utc(task.start_time),
            end=stored_to_utc(task.end_time),
            completed=task.completed,
            priority=task.priority,
            fixed=task.fixed,
            category=task.category,
        )

    @classmethod
    def from_new(cls, task: TaskCreate, tz: ZoneInfo) -> "Slot":
        return cls(
            id=None,
            name=task.name,
            start=request_to_utc(task.start_time, tz),
            end=request_to_utc(task.end_time, tz),
            completed=False,
            priority=task.priority,
            fixed=task.fixed,
            category=task.category,
        )

    @classmethod
    def from_occurrence(cls, item: Occurrence) -> "Slot":
        return cls(
            id=None,
            name=f"{item.name} (recurring task {item.recurring_task_id}, {item.occurrence_date.isoformat()})",
            start=item.start_time,
            end=item.end_time,
            completed=item.completed,
            priority=item.priority,
            fixed=item.fixed,
            category=item.category,
        )

    @property
    def label(self) -> str:
        return f"task {self.id}" if self.id is not None else f"occurrence {self.name}"

    def overlaps(self, other: "Slot") -> bool:
        return self.start < other.end and self.end > other.start


@dataclass
class Proposal:
    """A parsed proposal applied on top of the user's stored tasks."""

    tz: ZoneInfo
    new: list[Slot]
    updates: list[InternalTaskUpdate]
    existing: dict[int, Slot]  # stored tasks by id, with updates applied
    occurrences: list[Slot]    # recurring occurrences in the window
    stored_count: int
    issues: list[str]


# --- context and storage ---------------------------------------------------


def _timezone(runtime: ToolRuntime[AgentContext]) -> ZoneInfo:
    """Read the user's timezone from the agent context.

    There is deliberately no default: a missing or unknown value fails.
    """
    context = runtime.context
    value = (
        context.get("timezone")
        if isinstance(context, dict)
        else getattr(context, "timezone", None)
    )
    if not value:
        raise ValueError("Schedule tools require a timezone in AgentContext.")

    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"AgentContext timezone {value!r} is not a known IANA name.")


def _load_tasks(runtime: ToolRuntime[AgentContext]) -> list[Task]:
    """Read the user's tasks on a short-lived connection."""
    conn = get_db()
    try:
        return get_all(conn, int(runtime.context["user_id"]))
    finally:
        conn.close()


def _load_occurrences(runtime: ToolRuntime[AgentContext], start: datetime, end: datetime) -> list[Slot]:
    """The user's recurring occurrences overlapping ``start``..``end``."""
    from service.recurring import expand

    conn = get_db()
    try:
        return [Slot.from_occurrence(item) for item in expand(conn, int(runtime.context["user_id"]), start, end)]
    finally:
        conn.close()


# --- proposal parsing ------------------------------------------------------


def _describe(error: Exception) -> str:
    """Render a validation error as one compact line."""
    if isinstance(error, ValidationError):
        return "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
            for item in error.errors()
        )
    return str(error)


def _parse(
    model: type[M], raws: list[dict] | None, label: str
) -> tuple[list[M], list[str]]:
    """Parse each raw dict into ``model``, collecting one issue per failure."""
    parsed: list[M] = []
    issues: list[str] = []

    for index, raw in enumerate(raws or []):
        try:
            parsed.append(model(**raw))
        except (ValidationError, TypeError) as error:
            issues.append(f"{label}[{index}] is invalid: {_describe(error)}")

    return parsed, issues


def _priority_issue(label: str, priority: int | None) -> str | None:
    if priority is None or PRIORITY_MIN <= priority <= PRIORITY_MAX:
        return None
    return f"{label} priority {priority} is outside {PRIORITY_MIN}-{PRIORITY_MAX}"


def _apply_updates(
    existing: dict[int, Slot],
    updates: list[InternalTaskUpdate],
    tz: ZoneInfo,
) -> list[str]:
    """Apply updates to ``existing`` in place and return any issues.

    Fields left as None keep their stored value; ``fixed`` is always set.
    """
    issues: list[str] = []
    seen: set[int] = set()

    for update in updates:
        slot = existing.get(update.id)
        if slot is None:
            issues.append(f"update targets unknown task id {update.id}")
            continue
        if update.id in seen:
            issues.append(f"multiple updates target task {update.id}")
        seen.add(update.id)

        was_fixed = slot.fixed
        old_times = (slot.start, slot.end)

        if update.name is not None:
            slot.name = update.name
        if update.start_time is not None:
            slot.start = request_to_utc(update.start_time, tz)
        if update.end_time is not None:
            slot.end = request_to_utc(update.end_time, tz)
        if update.completed is not None:
            slot.completed = update.completed
        if update.priority is not None:
            slot.priority = update.priority
        if update.category is not None:
            slot.category = update.category
        slot.fixed = update.fixed

        if (was_fixed or slot.fixed) and (slot.start, slot.end) != old_times:
            issues.append(
                f"task {update.id} is fixed and must keep the time the user asked for"
            )
        if slot.end <= slot.start:
            issues.append(f"task {update.id} would end at or before it starts")

    return issues


def _build_proposal(
    runtime: ToolRuntime[AgentContext],
    raw_tasks: list[dict] | None,
    raw_updates: list[dict] | None,
    days: int = 7,
) -> Proposal:
    """Parse a proposal, check its priorities, and apply it to stored tasks.

    Recurring occurrences are expanded from now to ``days`` ahead, or to
    the end of the latest proposed task if that is further.
    """
    tz = _timezone(runtime)

    new_tasks, issues = _parse(TaskCreate, raw_tasks, "new task")
    updates, update_issues = _parse(InternalTaskUpdate, raw_updates, "update")
    issues += update_issues

    issues += filter(None, [
        *(_priority_issue(f"new task[{i}]", t.priority) for i, t in enumerate(new_tasks)),
        *(_priority_issue(f"update[{i}]", u.priority) for i, u in enumerate(updates)),
    ])

    stored = _load_tasks(runtime)
    existing = {task.id: Slot.from_task(task) for task in stored}
    issues += _apply_updates(existing, updates, tz)
    new = [Slot.from_new(task, tz) for task in new_tasks]

    now = datetime.now(timezone.utc)
    until = max([now + timedelta(days=days), *(slot.end for slot in new),
                 *(slot.end for slot in existing.values() if slot.id in {u.id for u in updates})])

    return Proposal(
        tz=tz,
        new=new,
        updates=updates,
        existing=existing,
        occurrences=_load_occurrences(runtime, now, until),
        stored_count=len(stored),
        issues=issues,
    )


# --- availability ----------------------------------------------------------


def _local_hour(day: date, hour: int, tz: ZoneInfo) -> datetime:
    """UTC instant for ``hour`` on local ``day``; 24 means the next midnight."""
    if hour == 24:
        day, hour = day + timedelta(days=1), 0
    return datetime.combine(day, time(hour), tzinfo=tz).astimezone(timezone.utc)


def _free_gaps(
    busy: list[tuple[datetime, datetime]],
    start: datetime,
    end: datetime,
    min_length: timedelta,
) -> list[tuple[datetime, datetime]]:
    """Gaps of at least ``min_length`` in [start, end) that no busy interval covers."""
    gaps: list[tuple[datetime, datetime]] = []
    cursor = start

    for busy_start, busy_end in sorted(busy):
        if busy_end <= cursor or busy_start >= end:
            continue
        if busy_start > cursor:
            gaps.append((cursor, busy_start))
        cursor = max(cursor, busy_end)

    if cursor < end:
        gaps.append((cursor, end))

    return [(a, b) for a, b in gaps if b - a >= min_length]


# --- tools -----------------------------------------------------------------


@tool
def get_available_slots(
    runtime: ToolRuntime[AgentContext],
    days: int = 7,
    min_minutes: int = 30,
    day_start_hour: int = 8,
    day_end_hour: int = 22,
) -> dict:
    """List the user's free time slots over the next few days.

    Availability is the complement of the user's unfinished tasks and
    recurring occurrences inside each day's ``day_start_hour``-
    ``day_end_hour`` window. Overlapping items are merged, and gaps shorter
    than ``min_minutes`` are dropped.

    The day window and every returned time are in the user's own timezone,
    which is taken from the agent context: ``day_start_hour=8`` means 8 am
    where the user is. Times come back with an explicit UTC offset.

    Args:
        days: how many days from now to look ahead.
        min_minutes: shortest gap worth reporting.
        day_start_hour: first hour of the daily availability window, local.
        day_end_hour: last hour of the daily availability window, local.

    Returns the planning window, the timezone in use, and a ``slots`` list of
    ``{start, end, minutes}``.
    """
    if days < 1:
        raise ValueError("days must be at least 1")
    if not 0 <= day_start_hour < day_end_hour <= 24:
        raise ValueError("day_start_hour must be before day_end_hour")

    tz = _timezone(runtime)
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=days)

    busy = [
        (max(slot.start, now), min(slot.end, horizon))
        for slot in [*map(Slot.from_task, _load_tasks(runtime)), *_load_occurrences(runtime, now, horizon)]
        if not slot.completed and slot.start < horizon and slot.end > now
    ]

    slots: list[tuple[datetime, datetime]] = []
    day = now.astimezone(tz).date()
    last_day = horizon.astimezone(tz).date()

    while day <= last_day:
        window_start = max(_local_hour(day, day_start_hour, tz), now)
        window_end = min(_local_hour(day, day_end_hour, tz), horizon)
        if window_start < window_end:
            slots += _free_gaps(busy, window_start, window_end, timedelta(minutes=min_minutes))
        day += timedelta(days=1)

    return {
        "timezone": tz.key,
        "utc_offset": utc_offset_label(tz),
        "now": now.astimezone(tz).isoformat(),
        "window_end": horizon.astimezone(tz).isoformat(),
        "day_start_hour": day_start_hour,
        "day_end_hour": day_end_hour,
        "min_minutes": min_minutes,
        "busy_tasks": len(busy),
        "slots": [
            {
                "start": start.astimezone(tz).isoformat(),
                "end": end.astimezone(tz).isoformat(),
                "minutes": int((end - start).total_seconds() // 60),
            }
            for start, end in slots
        ],
    }


@tool
def validate_schedule(
    runtime: ToolRuntime[AgentContext],
    tasks: list[dict] | None = None,
    updates: list[dict] | None = None,
    days: int = 7,
) -> dict:
    """Check a proposed schedule for hard-constraint violations.

    Pass the proposal as ``tasks`` (new tasks to create) and ``updates``
    (changes to existing tasks, each carrying its ``id``). ``valid`` is True
    only when ``issues`` is empty; ``warnings`` flag problems that are not
    hard violations, such as a start time in the past.

    A ``fixed`` task is immovable: its time is exactly the time the user
    asked for, so overlapping one is a violation and no update may move
    one. A task that is not fixed can still be relocated, but only by
    including an update that moves it; otherwise the collision stands.

    Recurring occurrences count like tasks. A flexible occurrence in the
    way can be moved with an ``occurrence_moves`` entry in the proposal;
    this tool doesn't apply those, so its overlap is still reported here.

    Checked:
        * every task and update parses against the task model
        * ``priority`` lies in 1-5 (5 is the highest priority)
        * each update targets a task the user owns
        * no update moves a fixed task
        * no new task overlaps a fixed commitment or an unmoved task
        * no new task overlaps another new task
        * an updated task does not start overlapping another task
        * new tasks end after they start and fit the planning window
    """
    if days < 1:
        raise ValueError("days must be at least 1")

    proposal = _build_proposal(runtime, tasks, updates, days)
    issues = proposal.issues
    warnings: list[str] = []

    now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=days)
    active = [slot for slot in [*proposal.existing.values(), *proposal.occurrences] if not slot.completed]

    # New tasks against the window and against existing tasks.
    for index, new in enumerate(proposal.new):
        label = f"new task[{index}] ({new.name})"

        if new.start < now:
            warnings.append(f"{label} starts in the past")
        if new.end > horizon:
            issues.append(f"{label} falls outside the {days}-day planning window")

        for slot in active:
            if not new.overlaps(slot):
                continue
            if slot.fixed:
                issues.append(f"{label} overlaps fixed commitment {slot.label}")
            elif slot.id is None:
                issues.append(
                    f"{label} overlaps {slot.label}; move that occurrence "
                    "with an occurrence move or reschedule the new task"
                )
            else:
                issues.append(
                    f"{label} overlaps task {slot.id}; move that task "
                    "with an update or reschedule the new task"
                )

    # New tasks against each other.
    for i, first in enumerate(proposal.new):
        for j in range(i + 1, len(proposal.new)):
            if first.overlaps(proposal.new[j]):
                issues.append(f"new task[{i}] overlaps new task[{j}]")

    # Updated tasks against every other existing task.
    updated_ids = {u.id for u in proposal.updates if u.id in proposal.existing}
    for task_id in updated_ids:
        moved = proposal.existing[task_id]
        if moved.completed:
            continue
        for other in active:
            if other is not moved and moved.overlaps(other):
                if other.id is not None:
                    target = f"{'fixed commitment' if other.fixed else 'task'} {other.id}"
                else:
                    target = f"{'fixed ' if other.fixed else ''}{other.label}"
                issues.append(f"task {task_id} would overlap {target}")

    return {
        "valid": not issues,
        "issues": issues,
        "warnings": warnings,
        "checked": {
            "new_tasks": len(proposal.new),
            "updates": len(proposal.updates),
            "existing_tasks": proposal.stored_count,
        },
    }


@tool
def score_schedule(
    runtime: ToolRuntime[AgentContext],
    tasks: list[dict] | None = None,
    updates: list[dict] | None = None,
    max_daily_hours: float = 8.0,
    min_session_minutes: int = 30,
) -> dict:
    """Score a proposed schedule from 0 (poor) to 100 (good).

    A deterministic heuristic that starts at 100 and subtracts, as reported
    in ``breakdown``:

        * overlaps: -25 per overlapping pair, or -40 when either task is a
          fixed commitment
        * priority_order: -3 per priority inversion, capped at -15. An
          inversion is a lower-priority task starting before a
          higher-priority one on the 1-5 scale, where 5 is the highest
        * daily_overload: -5 per hour above ``max_daily_hours`` on a day
        * fragmentation: -5 per new task shorter than ``min_session_minutes``
        * imbalance: up to -10 for uneven load between days

    A proposal that is not feasible (unparseable, a priority outside 1-5,
    or a reference to an unknown task id) scores 0, since its quality is
    meaningless until it is valid.
    """
    proposal = _build_proposal(runtime, tasks, updates)

    if proposal.issues:
        return {
            "score": 0,
            "breakdown": {},
            "notes": ["Proposal is not feasible, so it cannot be scored:", *proposal.issues],
            "tasks_evaluated": 0,
            "days_covered": 0,
        }

    slots = [s for s in [*proposal.existing.values(), *proposal.occurrences] if not s.completed] + proposal.new

    overlaps = fixed_overlaps = inversions = 0
    for i, first in enumerate(slots):
        for second in slots[i + 1:]:
            if first.overlaps(second):
                overlaps += 1
                fixed_overlaps += first.fixed or second.fixed

            earlier, later = sorted((first, second), key=lambda s: s.start)
            inversions += later.priority > earlier.priority

    # Load per local calendar day, in hours.
    per_day: dict[date, float] = defaultdict(float)
    for slot in slots:
        per_day[slot.start.astimezone(proposal.tz).date()] += (
            (slot.end - slot.start).total_seconds() / 3600
        )
    daily_hours = list(per_day.values())

    overload_hours = sum(max(0.0, hours - max_daily_hours) for hours in daily_hours)

    min_session = timedelta(minutes=min_session_minutes)
    short_sessions = sum(new.end - new.start < min_session for new in proposal.new)

    imbalance = 0.0
    if len(daily_hours) > 1:
        mean = sum(daily_hours) / len(daily_hours)
        variance = sum((h - mean) ** 2 for h in daily_hours) / len(daily_hours)
        imbalance = min(10.0, variance ** 0.5)

    breakdown = {
        "overlaps": -25 * (overlaps - fixed_overlaps) - 40 * fixed_overlaps,
        "priority_order": -min(15, 3 * inversions),
        "daily_overload": -round(5 * overload_hours),
        "fragmentation": -5 * short_sessions,
        "imbalance": -round(imbalance),
    }

    return {
        "score": max(0, min(100, 100 + sum(breakdown.values()))),
        "breakdown": breakdown,
        "notes": [
            f"{overlaps} overlapping task pair(s), {fixed_overlaps} involving a fixed commitment",
            f"{inversions} priority inversion(s)",
            f"{round(overload_hours, 1)} hour(s) scheduled above the {max_daily_hours}h daily limit",
            f"{short_sessions} new task(s) shorter than {min_session_minutes} minutes",
            f"daily load varies by about {round(imbalance, 1)}h",
        ],
        "tasks_evaluated": len(slots),
        "days_covered": len(per_day),
    }
