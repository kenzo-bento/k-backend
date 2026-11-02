from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from langchain.tools import tool, ToolRuntime
from pydantic import ValidationError

from agents.factory import AgentContext
import data.task as data
from data import get_db
from data.profile import get as get_profile
from data.task import request_to_utc
from error import Missing
from helper.time import resolve_timezone
from metrics.metrics import SCORE_MAX, evaluate_schedule
from model.task import Task
from schemas.schedule import ScheduleProposal

@tool
def get_task_history(runtime: ToolRuntime[AgentContext]) -> list[Task]:
    """Retrieve all existing tasks belonging to the current user.

    This is the authoritative source for existing task records.
    Returns task IDs, names, scheduled start/end times, categories,
    fixed status, completion status, and other available task fields.
    All datetimes are stored in UTC and must be converted to the
    user's timezone before interpreting local dates or times.

    Call this tool before proposing schedule changes. Use the returned
    records to avoid duplicate tasks and identify existing tasks that
    may need updates. Never invent task IDs or assume tasks exist when
    they are absent from the returned records.
    """
    user_id = int(runtime.context['user_id'])
    conn = get_db()
    try:
        return data.get_all(conn, user_id)
    finally:
        conn.close()

@tool
def get_next_week_tasks(runtime: ToolRuntime[AgentContext]) -> list[Task]:
    """Retrieve all tasks belonging to the user in the next week.
    """
    user_id = int(runtime.context['user_id'])
    conn = get_db()
    try:
        return data.get_next_week(conn, user_id)
    finally:
        conn.close()

@tool
def get_past_week_tasks(runtime: ToolRuntime[AgentContext]) -> list[Task]:
    """Retrieve all tasks belonging to the user in the previous week.
    """
    user_id = int(runtime.context['user_id'])
    conn = get_db()
    try:
        return data.get_previous_week(conn, user_id)
    finally:
        conn.close()

@tool
def get_quality_of_schedule(runtime: ToolRuntime[AgentContext], schedule: ScheduleProposal) -> dict:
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
    """
    user_id = int(runtime.context['user_id'])
    tz = resolve_timezone(runtime.context.get('timezone'))

    conn = get_db()
    try:
        existing_tasks = data.get_all(conn, user_id)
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


def _apply_proposal(existing: list[Task], schedule: ScheduleProposal, tz: ZoneInfo) -> list[Task]:
    """The user's tasks as they would be after ``schedule``, in memory.

    Updated tasks replace their stored version; new tasks get negative
    placeholder ids, which cannot collide with stored ones.
    """
    now = datetime.now(timezone.utc)
    tasks = {task.id: task for task in existing}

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
def get_all_future_tasks(runtime: ToolRuntime[AgentContext]) -> list[Task]:
    """Getting all future tasks of a user from the database."""
    user_id = int(runtime.context['user_id'])
    conn = get_db()
    try:
        return data.get_future_tasks(conn, user_id)
    finally:
        conn.close()