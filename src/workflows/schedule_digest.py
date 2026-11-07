"""The user's schedule as plain lines grouped by local day, for prompts.

Agents read this instead of fetching the schedule with tools: one fetch
turn re-sends the whole conversation, and the full records carry fields
no agent uses. Shared by the schedulers and the reviewer.
"""

from datetime import date, datetime, time, timedelta, timezone

import data.all_day as all_day_data
from data import Connection, get_db
from helper.time import resolve_timezone
from model.all_day import AllDayTask
from model.task import CalendarItem
from service.calendar import get_items


def local_date(moment: datetime, tz) -> date:
    return moment.astimezone(tz).date()


def line(item: CalendarItem, tz, marks: dict | None = None) -> str:
    """``  14:00-15:30  task 42 "Essay" (flexible, work, priority 3)``,
    with ``[mark]`` when ``marks`` names the item (keys as in
    ``reviewing_workflow._markers``)."""
    marks = marks or {}
    start = item.start_time.astimezone(tz)
    end = item.end_time.astimezone(tz)
    if item.kind == "task":
        ref = f"task {item.id}"
        mark = marks.get(("task", item.id))
    else:
        ref = (f"occurrence of recurring task {item.recurring_task_id} "
               f"on {item.occurrence_date.isoformat()}")
        mark = (marks.get(("occurrence", item.recurring_task_id, item.occurrence_date))
                or marks.get(("series", item.recurring_task_id)))
    facts = ["fixed" if item.fixed else "flexible", item.category, f"priority {item.priority}"]
    if item.completed:
        facts.append("completed")
    if item.moved:
        facts.append("moved this week")
    suffix = f"  [{mark}]" if mark else ""
    return f"  {start:%H:%M}-{end:%H:%M}  {ref} \"{item.name}\" ({', '.join(facts)}){suffix}"


def all_day_line(task: AllDayTask, marks: dict | None = None) -> str:
    """``  all day  all_day 9 "Trip" (Fri 2026-11-13 to Sun 2026-11-15, fixed, personal)``.
    All-day items never block time."""
    mark = (marks or {}).get(("all_day", task.id))
    facts = ["fixed" if task.fixed else "flexible", task.category]
    if task.end_date != task.start_date:
        facts.insert(0, f"{task.start_date:%a %Y-%m-%d} to {task.end_date:%a %Y-%m-%d}")
    if task.completed:
        facts.append("completed")
    suffix = f"  [{mark}]" if mark else ""
    return f"  all day      all_day {task.id} \"{task.name}\" ({', '.join(facts)}){suffix}"


def render(conn: Connection, user_id: int, tz, days: list[date], marks: dict | None = None) -> str:
    """Every item starting on one of ``days`` (local), grouped by day, and
    every all-day item covering one, first in its day. All-day items don't
    block time; they are context."""
    if not days:
        return "(No days.)"
    start = datetime.combine(days[0], time(), tzinfo=tz).astimezone(timezone.utc)
    end = datetime.combine(days[-1] + timedelta(days=1), time(), tzinfo=tz).astimezone(timezone.utc)
    items = get_items(conn, user_id, start, end)
    all_day = all_day_data.get_range(conn, user_id, days[0], days[-1])

    wanted = set(days)
    by_day: dict[date, list[CalendarItem]] = {day: [] for day in days}
    for item in items:
        day = local_date(item.start_time, tz)
        if day in wanted:
            by_day[day].append(item)

    lines = []
    for day in days:
        lines.append(f"{day:%a %Y-%m-%d}")
        entries = sorted(by_day[day], key=lambda item: item.start_time)
        covering = [task for task in all_day if task.covers(day)]
        lines.extend(all_day_line(task, marks) for task in covering)
        lines.extend(line(item, tz, marks) for item in entries)
        if not entries and not covering:
            lines.append("  (nothing scheduled)")
    return "\n".join(lines)


def upcoming(user_id: int, tz_name: str, days: int = 7) -> str:
    """The next ``days`` local days, starting today."""
    tz = resolve_timezone(tz_name)
    today = datetime.now(tz).date()
    conn = get_db()
    try:
        return render(conn, user_id, tz, [today + timedelta(days=i) for i in range(days)])
    finally:
        conn.close()


# --- what the user has, for matching references ("my workout") to items -------

INVENTORY_DAYS = 14
INVENTORY_MAX_TASKS = 80
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def inventory(user_id: int, tz_name: str) -> tuple[str, dict[str, set[int]]]:
    """The user's weekly series, their one-off tasks and their all-day
    items from today through the next two weeks, as prompt lines, plus the
    ids listed, by kind (``{"task": {...}, "series": {...}, "all_day": {...}}``).

    Lets the characterizer tell a one-off task from a weekly series or an
    all-day item before a scheduler is chosen.
    """
    import data.recurring as recurring_data

    tz = resolve_timezone(tz_name)
    today = datetime.now(tz).date()
    start = datetime.combine(today, time(), tzinfo=tz).astimezone(timezone.utc)
    end = start + timedelta(days=INVENTORY_DAYS)

    conn = get_db()
    try:
        rules = recurring_data.get_active(conn, user_id, today)
        items = [item for item in get_items(conn, user_id, start, end) if item.kind == "task"]
        all_day = all_day_data.get_range(conn, user_id, today, today + timedelta(days=INVENTORY_DAYS - 1))
    finally:
        conn.close()

    lines = ["Weekly series:"]
    for rule in sorted(rules, key=lambda r: (r.day_of_week, r.start_time)):
        lines.append(
            f"  series {rule.id} \"{rule.title}\" every {WEEKDAYS[rule.day_of_week]} "
            f"{rule.start_time:%H:%M}-{rule.end_time:%H:%M} "
            f"({'fixed' if rule.fixed else 'flexible'}, {rule.category})"
        )
    if not rules:
        lines.append("  (none)")

    lines.append(f"One-off tasks, today through the next {INVENTORY_DAYS} days:")
    shown = sorted(items, key=lambda item: item.start_time)[:INVENTORY_MAX_TASKS]
    for item in shown:
        local = item.start_time.astimezone(tz)
        end_local = item.end_time.astimezone(tz)
        facts = ["fixed" if item.fixed else "flexible", item.category]
        if item.completed:
            facts.append("completed")
        lines.append(f"  task {item.id} \"{item.name}\" {local:%a %Y-%m-%d %H:%M}-{end_local:%H:%M} "
                     f"({', '.join(facts)})")
    if not shown:
        lines.append("  (none)")
    if len(items) > len(shown):
        lines.append(f"  (and {len(items) - len(shown)} more)")

    lines.append(f"All-day items, today through the next {INVENTORY_DAYS} days:")
    for task in all_day[:INVENTORY_MAX_TASKS]:
        when = f"{task.start_date:%a %Y-%m-%d}"
        if task.end_date != task.start_date:
            when += f" to {task.end_date:%a %Y-%m-%d}"
        facts = ["fixed" if task.fixed else "flexible", task.category]
        if task.completed:
            facts.append("completed")
        lines.append(f"  all_day {task.id} \"{task.name}\" {when} ({', '.join(facts)})")
    if not all_day:
        lines.append("  (none)")
    if len(all_day) > INVENTORY_MAX_TASKS:
        lines.append(f"  (and {len(all_day) - INVENTORY_MAX_TASKS} more)")

    known = {"task": {item.id for item in items}, "series": {rule.id for rule in rules},
             "all_day": {task.id for task in all_day}}
    return "\n".join(lines), known
