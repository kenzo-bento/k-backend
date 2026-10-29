from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from langchain.tools import ToolRuntime, tool
from pydantic import ValidationError

from model.task import InternalTaskUpdate, Task, TaskCreate
from agents.factory import AgentContext
from data import get_db
from data.task import get_all, request_to_utc, stored_to_utc
from helper.time import utc_offset_label


# Priority uses a 1-5 scale where 5 is the highest priority.
PRIORITY_MIN = 1
PRIORITY_MAX = 5


def _timezone(runtime: ToolRuntime[AgentContext]) -> ZoneInfo:
    """Read the user's timezone from the injected agent context.

    There is deliberately no default. A missing or unusable value fails instead.
    """
    context = runtime.context
    value = (
        context.get("timezone")
        if isinstance(context, dict)
        else getattr(context, "timezone", None)
    )

    if not value:
        raise ValueError(
            "Schedule tools require a timezone in AgentContext."
        )

    try:
        return ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(
            f"AgentContext timezone {value!r} is not a known IANA name."
        )


def _load_tasks(runtime: ToolRuntime[AgentContext]) -> list[Task]:
    """Read the user's tasks on a short-lived connection."""
    conn = get_db()
    try:
        return get_all(conn, int(runtime.context['user_id']))
    finally:
        conn.close()


def _overlaps(
    a_start: datetime,
    a_end: datetime,
    b_start: datetime,
    b_end: datetime,
) -> bool:
    return a_start < b_end and a_end > b_start


def _describe(error: Exception) -> str:
    """Render a validation error as one compact, readable line."""
    if isinstance(error, ValidationError):
        return "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
            for item in error.errors()
        )

    return str(error)


def _parse_tasks(
    raw_tasks: list[dict] | None,
) -> tuple[list[TaskCreate], list[str]]:
    parsed: list[TaskCreate] = []
    issues: list[str] = []

    for index, raw in enumerate(raw_tasks or []):
        try:
            parsed.append(TaskCreate(**raw))
        except (ValidationError, TypeError) as error:
            issues.append(f"new task[{index}] is invalid: {_describe(error)}")

    return parsed, issues


def _parse_updates(
    raw_updates: list[dict] | None,
) -> tuple[list[InternalTaskUpdate], list[str]]:
    parsed: list[InternalTaskUpdate] = []
    issues: list[str] = []

    for index, raw in enumerate(raw_updates or []):
        try:
            parsed.append(InternalTaskUpdate(**raw))
        except (ValidationError, TypeError) as error:
            issues.append(f"update[{index}] is invalid: {_describe(error)}")

    return parsed, issues


def _priority_issues(
    tasks: list[TaskCreate],
    updates: list[InternalTaskUpdate],
) -> list[str]:
    """Flag priorities that fall outside the 1-5 scale."""
    issues: list[str] = []

    for index, task in enumerate(tasks):
        if not PRIORITY_MIN <= task.priority <= PRIORITY_MAX:
            issues.append(
                f"new task[{index}] priority {task.priority} is outside "
                f"{PRIORITY_MIN}-{PRIORITY_MAX}"
            )

    for index, update in enumerate(updates):
        if not PRIORITY_MIN <= update.priority <= PRIORITY_MAX:
            issues.append(
                f"update[{index}] priority {update.priority} is outside "
                f"{PRIORITY_MIN}-{PRIORITY_MAX}"
            )

    return issues


def _project(
    tasks: list[Task],
    updates: list[InternalTaskUpdate],
    tz: ZoneInfo,
) -> tuple[dict[int, dict], list[str]]:
    """Apply updates to existing tasks and return working rows by id.

    Updates always carry every field of the task model, so applying one
    replaces the corresponding values on the target task. Stored times are
    UTC; update times are read in the user's ``tz``.
    """
    rows = {
        task.id: {
            "id": task.id,
            "name": task.name,
            "start": stored_to_utc(task.start_time),
            "end": stored_to_utc(task.end_time),
            "completed": task.completed,
            "priority": task.priority,
            "fixed": task.fixed,
            "category": task.category,
        }
        for task in tasks
    }

    issues: list[str] = []
    touched: set[int] = set()

    for update in updates:
        row = rows.get(update.id)

        if row is None:
            issues.append(f"update targets unknown task id {update.id}")
            continue

        if update.id in touched:
            issues.append(f"multiple updates target task {update.id}")

        touched.add(update.id)

        was_fixed = row["fixed"]
        previous_start, previous_end = row["start"], row["end"]

        if update.name is not None:
            row["name"] = update.name
        if update.start_time is not None:
            row["start"] = request_to_utc(update.start_time, tz)
        if update.end_time is not None:
            row["end"] = request_to_utc(update.end_time, tz)
        if update.completed is not None:
            row["completed"] = update.completed

        row["priority"] = update.priority
        row["fixed"] = update.fixed
        row["category"] = update.category

        if (was_fixed or update.fixed) and (
            row["start"] != previous_start or row["end"] != previous_end
        ):
            issues.append(
                f"task {update.id} is fixed and must keep the time the "
                "user asked for"
            )

        if row["end"] <= row["start"]:
            issues.append(f"task {update.id} would end at or before it starts")

    return rows, issues


def _day_boundary(day, hour: int, tz: ZoneInfo) -> datetime:
    """UTC instant for ``hour`` on local ``day``; 24 means next midnight."""
    if hour == 24:
        day = day + timedelta(days=1)
        hour = 0

    return datetime.combine(day, time(hour), tzinfo=tz).astimezone(timezone.utc)


def _free_intervals(
    busy: list[tuple[datetime, datetime]],
    start: datetime,
    end: datetime,
    min_minutes: int,
) -> list[tuple[datetime, datetime]]:
    """Return gaps in [start, end) that no busy interval covers."""
    cuts = sorted(
        (max(b_start, start), min(b_end, end))
        for b_start, b_end in busy
        if b_start < end and b_end > start
    )

    free: list[tuple[datetime, datetime]] = []
    cursor = start

    for cut_start, cut_end in cuts:
        if cut_start > cursor:
            free.append((cursor, cut_start))
        cursor = max(cursor, cut_end)

    if cursor < end:
        free.append((cursor, end))

    return [
        (gap_start, gap_end)
        for gap_start, gap_end in free
        if gap_end - gap_start >= timedelta(minutes=min_minutes)
    ]


@tool
def get_available_slots(
    runtime: ToolRuntime[AgentContext],
    days: int = 7,
    min_minutes: int = 30,
    day_start_hour: int = 8,
    day_end_hour: int = 22,
) -> dict:
    """List the user's free time slots over the next few days.

    Availability is the complement of the user's unfinished tasks inside
    each day's ``day_start_hour``-``day_end_hour`` window. Overlapping tasks
    are merged, and gaps shorter than ``min_minutes`` are dropped.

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

    tasks = _load_tasks(runtime)
    busy = [
        (
            max(stored_to_utc(task.start_time), now),
            min(stored_to_utc(task.end_time), horizon),
        )
        for task in tasks
        if not task.completed
        and stored_to_utc(task.start_time) < horizon
        and stored_to_utc(task.end_time) > now
    ]

    slots: list[tuple[datetime, datetime]] = []
    day = now.astimezone(tz).date()

    while day <= horizon.astimezone(tz).date():
        window_start = max(_day_boundary(day, day_start_hour, tz), now)
        window_end = min(_day_boundary(day, day_end_hour, tz), horizon)

        if window_start < window_end:
            slots.extend(_free_intervals(busy, window_start, window_end, min_minutes))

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
                "start": slot_start.astimezone(tz).isoformat(),
                "end": slot_end.astimezone(tz).isoformat(),
                "minutes": int((slot_end - slot_start).total_seconds() // 60),
            }
            for slot_start, slot_end in slots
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

    parsed_tasks, issues = _parse_tasks(tasks)
    parsed_updates, update_issues = _parse_updates(updates)
    issues.extend(update_issues)
    issues.extend(_priority_issues(parsed_tasks, parsed_updates))

    tz = _timezone(runtime)
    tasks_in_db = _load_tasks(runtime)
    rows, projection_issues = _project(tasks_in_db, parsed_updates, tz)
    issues.extend(projection_issues)

    now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=days)

    busy = [
        (row["start"], row["end"], row["id"], row["fixed"])
        for row in rows.values()
        if not row["completed"]
    ]

    warnings: list[str] = []

    for index, task in enumerate(parsed_tasks):
        start = request_to_utc(task.start_time, tz)
        end = request_to_utc(task.end_time, tz)
        label = f"new task[{index}] ({task.name})"

        if start < now:
            warnings.append(f"{label} starts in the past")
        if start >= horizon or end > horizon:
            issues.append(f"{label} falls outside the {days}-day planning window")

        for busy_start, busy_end, busy_id, busy_fixed in busy:
            if _overlaps(start, end, busy_start, busy_end):
                if busy_fixed:
                    issues.append(
                        f"{label} overlaps fixed commitment task {busy_id}"
                    )
                else:
                    issues.append(
                        f"{label} overlaps task {busy_id}; move that task "
                        "with an update or reschedule the new task"
                    )

    for i in range(len(parsed_tasks)):
        for j in range(i + 1, len(parsed_tasks)):
            if _overlaps(
                request_to_utc(parsed_tasks[i].start_time, tz),
                request_to_utc(parsed_tasks[i].end_time, tz),
                request_to_utc(parsed_tasks[j].start_time, tz),
                request_to_utc(parsed_tasks[j].end_time, tz),
            ):
                issues.append(f"new task[{i}] overlaps new task[{j}]")

    updated_ids = {update.id for update in parsed_updates if update.id in rows}

    for task_id in updated_ids:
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

    return {
        "valid": not issues,
        "issues": issues,
        "warnings": warnings,
        "checked": {
            "new_tasks": len(parsed_tasks),
            "updates": len(parsed_updates),
            "existing_tasks": len(tasks_in_db),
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
    parsed_tasks, issues = _parse_tasks(tasks)
    parsed_updates, update_issues = _parse_updates(updates)
    issues.extend(update_issues)
    issues.extend(_priority_issues(parsed_tasks, parsed_updates))

    tz = _timezone(runtime)
    tasks_in_db = _load_tasks(runtime)
    rows, projection_issues = _project(tasks_in_db, parsed_updates, tz)
    issues.extend(projection_issues)

    if issues:
        return {
            "score": 0,
            "breakdown": {},
            "notes": ["Proposal is not feasible, so it cannot be scored:", *issues],
            "tasks_evaluated": 0,
            "days_covered": 0,
        }

    intervals = [
        {
            "start": row["start"],
            "end": row["end"],
            "priority": row["priority"],
            "fixed": row["fixed"],
        }
        for row in rows.values()
        if not row["completed"]
    ]
    intervals.extend(
        {
            "start": request_to_utc(task.start_time, tz),
            "end": request_to_utc(task.end_time, tz),
            "priority": task.priority,
            "fixed": task.fixed,
        }
        for task in parsed_tasks
    )

    overlap_pairs = 0
    fixed_overlap_pairs = 0
    inversions = 0

    for i in range(len(intervals)):
        for j in range(i + 1, len(intervals)):
            first, second = intervals[i], intervals[j]

            if _overlaps(
                first["start"], first["end"], second["start"], second["end"]
            ):
                overlap_pairs += 1
                if first["fixed"] or second["fixed"]:
                    fixed_overlap_pairs += 1

            earlier, later = (
                (first, second)
                if first["start"] <= second["start"]
                else (second, first)
            )
            if later["priority"] > earlier["priority"]:
                inversions += 1

    per_day: dict[object, timedelta] = defaultdict(timedelta)

    for interval in intervals:
        per_day[interval["start"].date()] += interval["end"] - interval["start"]

    overload_hours = sum(
        max(0.0, total.total_seconds() / 3600 - max_daily_hours)
        for total in per_day.values()
    )

    short_sessions = sum(
        1
        for task in parsed_tasks
        if request_to_utc(task.end_time, tz) - request_to_utc(task.start_time, tz)
        < timedelta(minutes=min_session_minutes)
    )

    daily_hours = [total.total_seconds() / 3600 for total in per_day.values()]
    imbalance = 0.0

    if len(daily_hours) > 1:
        mean = sum(daily_hours) / len(daily_hours)
        variance = sum((hours - mean) ** 2 for hours in daily_hours) / len(
            daily_hours
        )
        imbalance = min(10.0, variance ** 0.5)

    breakdown = {
        "overlaps": -25 * (overlap_pairs - fixed_overlap_pairs)
        - 40 * fixed_overlap_pairs,
        "priority_order": -min(15, 3 * inversions),
        "daily_overload": -round(5 * overload_hours),
        "fragmentation": -5 * short_sessions,
        "imbalance": -round(imbalance),
    }

    score = max(0, min(100, 100 + sum(breakdown.values())))

    notes = [
        f"{overlap_pairs} overlapping task pair(s), "
        f"{fixed_overlap_pairs} involving a fixed commitment",
        f"{inversions} priority inversion(s)",
        f"{round(overload_hours, 1)} hour(s) scheduled above the "
        f"{max_daily_hours}h daily limit",
        f"{short_sessions} new task(s) shorter than {min_session_minutes} minutes",
        f"daily load varies by about {round(imbalance, 1)}h",
    ]

    return {
        "score": score,
        "breakdown": breakdown,
        "notes": notes,
        "tasks_evaluated": len(intervals),
        "days_covered": len(per_day),
    }
