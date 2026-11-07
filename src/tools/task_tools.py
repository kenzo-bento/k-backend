from datetime import date, datetime, time, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

from langchain.tools import tool, ToolRuntime
from pydantic import BaseModel, ValidationError

from agents.factory import AgentContext
import data.all_day as all_day_data
import data.recurring as recurring_data
import data.task as data
from data import get_db
from data.profile import get as get_profile
from data.task import request_to_utc
from error import Missing
from helper.time import resolve_timezone
from metrics.metrics import SCORE_MAX, evaluate_schedule
from model.all_day import AllDayTask
from model.task import CalendarItem, RecurringTask, Task
from service.calendar import as_task, load_items, synthetic_id
from service.recurring import expand
from schemas.schedule import TaskProposal

class ScheduleItem(BaseModel):
    """One task or occurrence, with only the fields the agents use.

    The full records carry bookkeeping (Google event ids, projects,
    timestamps) that cost tokens on every call without informing a plan.
    """

    kind: Literal["task", "occurrence"]
    id: int | None = None
    recurring_task_id: int | None = None
    occurrence_date: date | None = None
    name: str
    start_time: datetime
    end_time: datetime
    completed: bool
    fixed: bool
    category: str
    priority: int
    moved: bool = False

    @classmethod
    def of(cls, item: CalendarItem) -> "ScheduleItem":
        return cls(**item.model_dump(include=set(cls.model_fields)))


# Windows for the data tools: the default span, and the most one call may
# ask for. Unbounded lookups returned up to 345,000 characters.
DEFAULT_AHEAD = timedelta(days=28)
MAX_SPAN = timedelta(weeks=8)
DEFAULT_HISTORY_DAYS = 56


def _window(runtime, start_date: date | None, end_date: date | None, default_start: date,
            default_span: timedelta) -> tuple[datetime, datetime]:
    """The UTC range for local ``start_date``..``end_date`` (inclusive),
    defaulted and clamped to ``MAX_SPAN``."""
    tz = resolve_timezone(runtime.context.get('timezone'))
    first = start_date or default_start
    last = end_date or (first + default_span - timedelta(days=1))
    if last < first:
        first, last = last, first
    last = min(last, first + MAX_SPAN - timedelta(days=1))
    start = datetime.combine(first, time(), tzinfo=tz)
    end = datetime.combine(last + timedelta(days=1), time(), tzinfo=tz)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


def _today(runtime) -> date:
    return datetime.now(resolve_timezone(runtime.context.get('timezone'))).date()


@tool
def get_task_history(
    runtime: ToolRuntime[AgentContext],
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[ScheduleItem]:
    """Retrieve the user's tasks and recurring occurrences between two local
    dates (inclusive), to study how they actually spend their time.

    Defaults to the last eight weeks through four weeks ahead. A range you
    give covers at most eight weeks; call again for an earlier range if
    you need it. Returns ids, names, UTC start/end times, category, priority
    and whether each item was fixed, completed or moved. Never invent task
    ids or assume a task exists when it isn't returned.
    """
    today = _today(runtime)
    if start_date is None and end_date is None:
        first = today - timedelta(days=DEFAULT_HISTORY_DAYS)
        start, _ = _window(runtime, first, None, first, MAX_SPAN)
        _, end = _window(runtime, today, None, today, DEFAULT_AHEAD)
    else:
        start, end = _window(runtime, start_date, end_date, today - timedelta(days=DEFAULT_HISTORY_DAYS), MAX_SPAN)
    return [ScheduleItem.of(item) for item in load_items(int(runtime.context['user_id']), start, end)]


@tool
def get_next_week_tasks(runtime: ToolRuntime[AgentContext]) -> list[CalendarItem]:
    """Retrieve everything on the user's schedule in the next seven days:
    one-off tasks and occurrences of recurring tasks.

    A task has ``kind="task"`` and an ``id``. An occurrence has
    ``kind="occurrence"``, no id, and is identified by ``recurring_task_id``
    and ``occurrence_date``; ``fixed`` says whether it may be moved, and
    ``moved`` whether it already was. Times are UTC.
    """
    now = datetime.now(timezone.utc)
    return load_items(int(runtime.context['user_id']), now, now + timedelta(days=7))

@tool
def get_past_week_tasks(runtime: ToolRuntime[AgentContext]) -> list[CalendarItem]:
    """Retrieve everything on the user's schedule in the previous seven
    days: one-off tasks and occurrences of recurring tasks (see
    get_next_week_tasks).
    """
    now = datetime.now(timezone.utc)
    return load_items(int(runtime.context['user_id']), now - timedelta(days=7), now)

@tool
def get_quality_of_schedule(runtime: ToolRuntime[AgentContext], schedule: TaskProposal) -> dict:
    """Score the week the user would have if ``schedule`` were applied.

    Pass the proposal exactly as you would return it: ``tasks`` are new
    tasks to create and ``updates`` change existing tasks by ``id``. Times
    without a UTC offset are read in the user's timezone. The proposal is
    applied on top of the user's stored tasks in memory only; nothing is
    written.

    Scores the seven days starting today in the user's timezone. Returns
    ``score`` (overall quality, 1-100, higher is better), a 1-100 score per
    metric (workload_distribution, scheduling_efficiency,
    priority_alignment, behavioral_realism, preference_alignment; null when
    the week gives it nothing to measure) and ``details`` with the figures
    behind them, such as overloaded days, wasted minutes or tasks outside
    waking hours. Updates naming unknown task ids are ignored here; use
    the schedule validator to catch them.

    Recurring occurrences in the week count like tasks; the proposal's
    ``occurrence_moves`` and ``occurrence_cancels`` are applied to them.
    """
    user_id = int(runtime.context['user_id'])
    tz = resolve_timezone(runtime.context.get('timezone'))
    week_start = datetime.combine(datetime.now(tz).date(), datetime.min.time(), tzinfo=tz)

    conn = get_db()
    try:
        existing_tasks = data.get_all(conn, user_id) + [
            as_task(CalendarItem.from_occurrence(o))
            for o in expand(conn, user_id, week_start, week_start + timedelta(days=8))
        ]
        try:
            profile = get_profile(conn, user_id)
        except Missing:
            profile = None
    finally:
        conn.close()

    # Completed tasks are done; the score is about the week still ahead.
    tasks = [
        task
        for task in _apply_proposal(existing_tasks, schedule, tz)
        if not task.completed
    ]

    quality = evaluate_schedule(
        tasks,
        profile=profile,
        timezone=tz.key,
        week_start=datetime.now(tz).date(),
    )

    return {
        "score": quality.overall if quality.overall is not None else SCORE_MAX,
        **quality.model_dump(mode="json", exclude={"overall"}),
    }


def _apply_proposal(existing: list[Task], schedule: TaskProposal, tz: ZoneInfo) -> list[Task]:
    """The user's tasks as they would be after ``schedule``, in memory.

    Updated tasks replace their stored version; new tasks get negative
    placeholder ids, which cannot collide with stored ones. Occurrences
    (keyed by ``synthetic_id``) are moved or dropped as the proposal says.
    """
    now = datetime.now(timezone.utc)
    tasks = {task.id: task for task in existing}

    for move in getattr(schedule, "occurrence_moves", []):
        key = synthetic_id(move.recurring_task_id, move.occurrence_date)
        if key in tasks:
            tasks[key] = Task(**{**tasks[key].model_dump(),
                                 "start_time": request_to_utc(move.new_start_time, tz),
                                 "end_time": request_to_utc(move.new_end_time, tz)})
    for cancel in getattr(schedule, "occurrence_cancels", []):
        tasks.pop(synthetic_id(cancel.recurring_task_id, cancel.occurrence_date), None)

    for update in schedule.updates:
        current = tasks.get(update.id)
        if current is None:
            continue

        changes = update.model_dump(exclude={"id"}, exclude_none=True)
        for field in ("start_time", "end_time"):
            if field in changes:
                changes[field] = request_to_utc(changes[field], tz)

        try:
            tasks[update.id] = Task(**{**current.model_dump(), **changes, "updated_at": now})
        except ValidationError:
            # An update that ends before it starts; the validator reports it.
            continue

    for index, new in enumerate(schedule.tasks, start=1):
        tasks[-index] = Task(
            id=-index,
            name=new.name,
            start_time=request_to_utc(new.start_time, tz),
            end_time=request_to_utc(new.end_time, tz),
            completed=False,
            priority=new.priority,
            fixed=new.fixed,
            category=new.category,
            updated_at=now,
        )

    return list(tasks.values())

@tool
def get_all_future_tasks(
    runtime: ToolRuntime[AgentContext],
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[ScheduleItem]:
    """Retrieve what is on the user's schedule between two local dates
    (inclusive): one-off tasks and occurrences of recurring tasks (see
    get_next_week_tasks for the fields). Times are UTC.

    Defaults to today through the next four weeks. One call covers at most
    eight weeks; ask for a later range when you place work further out.
    Recurring tasks repeat beyond any range; call get_recurring_tasks
    before placing anything far ahead.
    """
    today = _today(runtime)
    start, end = _window(runtime, start_date, end_date, today, DEFAULT_AHEAD)
    start = max(start, datetime.now(timezone.utc)) if start_date is None else start
    return [ScheduleItem.of(item) for item in load_items(int(runtime.context['user_id']), start, end)]

@tool
def get_recurring_tasks(runtime: ToolRuntime[AgentContext]) -> list[RecurringTask]:
    """Retrieve the user's recurring task rules.

    This is the authoritative source for recurring task IDs. Each rule
    repeats weekly on ``day_of_week`` (0 = Monday ... 6 = Sunday) from
    ``start_date`` until ``end_date`` (None: indefinitely). ``start_time``
    and ``end_time`` are local wall-clock times in the rule's ``timezone``.

    Only rules that haven't ended are returned. Their occurrences appear in
    the task tools as ``kind="occurrence"`` items carrying the rule's
    ``recurring_task_id``. The task tools only cover a few weeks, but every
    rule continues beyond them, so a task placed further out must still
    avoid each rule's weekday and time.

    Use this tool before creating a recurring task, to avoid duplicating an
    existing rule, and before updating or deleting one, to get its real ID.
    Never invent recurring task IDs.
    """
    user_id = int(runtime.context['user_id'])
    conn = get_db()
    try:
        return recurring_data.get_active(conn, user_id, datetime.now(timezone.utc).date())
    finally:
        conn.close()

ALL_DAY_DEFAULT_AHEAD = timedelta(days=60)
ALL_DAY_MAX_SPAN = timedelta(days=400)


@tool
def get_all_day_tasks(
    runtime: ToolRuntime[AgentContext],
    start_date: date | None = None,
    end_date: date | None = None,
) -> list[AllDayTask]:
    """Retrieve the user's all-day items covering any day between two local
    dates (inclusive). This is the authoritative source for all-day IDs.

    An all-day item has ``start_date`` and ``end_date`` (inclusive), local
    calendar dates with no time of day; it never blocks time. Defaults to
    today through the next 60 days; one call covers at most 400 days.

    Use this before creating an all-day item, to avoid duplicating one, and
    before updating or deleting one, to get its real ID. Never invent IDs.
    """
    first = start_date or _today(runtime)
    last = end_date or (first + ALL_DAY_DEFAULT_AHEAD)
    if last < first:
        first, last = last, first
    last = min(last, first + ALL_DAY_MAX_SPAN)
    conn = get_db()
    try:
        return all_day_data.get_range(conn, int(runtime.context['user_id']), first, last)
    finally:
        conn.close()
