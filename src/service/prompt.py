from model.task import TaskCreate, Task
from model.prompt import Prompt
from datetime import datetime, timedelta, timezone
from sqlite3 import Connection
from data.routine import (
    get_routine_profile,
    update_routine_profile
)
import data.task as data
from llm.scheduling import schedule_tasks
from llm.personalize import get_routines


def as_utc(dt: datetime) -> datetime:
    """Convert a timezone-aware datetime to UTC."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Datetime must include a timezone")
    return dt.astimezone(timezone.utc)


def validate_scheduled_tasks(
    new_tasks: list[TaskCreate],
    existing_tasks: list[Task],
    planning_start: datetime,
    planning_end: datetime,
) -> None:
    # An empty list is valid.
    if not new_tasks:
        return

    window_start = as_utc(planning_start)
    window_end = as_utc(planning_end)

    # Validate each task's time range and planning window.
    for task in new_tasks:
        task_start = as_utc(task.start_time)
        task_end = as_utc(task.end_time)

        if task_end <= task_start:
            raise ValueError(
                f"Task '{task.name}' must end after it starts"
            )

        if task_start < window_start or task_end > window_end:
            raise ValueError(
                f"Task '{task.name}' is outside the planning window"
            )

    # Check for overlap with existing tasks.
    for task in new_tasks:
        for existing in existing_tasks:
            if (
                as_utc(task.start_time) < as_utc(existing.end_time)
                and as_utc(task.end_time) > as_utc(existing.start_time)
            ):
                raise ValueError(
                    f"Task '{task.name}' overlaps with "
                    f"existing task '{existing.name}'"
                )

    # Check for overlap between newly generated tasks.
    for i, task_a in enumerate(new_tasks):
        for task_b in new_tasks[i + 1:]:
            if (
                as_utc(task_a.start_time) < as_utc(task_b.end_time)
                and as_utc(task_a.end_time) > as_utc(task_b.start_time)
            ):
                raise ValueError(
                    f"Task '{task_a.name}' overlaps with "
                    f"new task '{task_b.name}'"
                )



def create(
    conn: Connection,
    prompt: Prompt,
    user_id: int,
) -> list[Task] | ValueError:

    ROUTINE_UPDATE_INTERVAL = 50

    routine = get_routine_profile(conn, user_id)

    existing_tasks = data.get_next_week(conn, user_id)

    now = datetime.now(timezone.utc)
    planning_start = now
    planning_end = planning_start + timedelta(days = 7)

    tasks = schedule_tasks(
        user_prompt = prompt.input,
        existing_tasks = existing_tasks,
        routine_preferences = routine.model_dump(mode='json'),
        planning_start = planning_start,
        planning_end = planning_end,
        timezone = routine.timezone,
    )

    if not tasks:
        return []

    validate_scheduled_tasks(
        new_tasks=tasks,
        existing_tasks=existing_tasks,
        planning_start=planning_start,
        planning_end=planning_end,
    )

    previous_count = data.count_tasks(conn, user_id)

    # Keep the LLM call out of the transaction so no write lock is held.
    with conn:
        saved_tasks = data.create(conn, tasks, user_id)
        current_count = data.count_tasks(conn, user_id)

    if (
        current_count // ROUTINE_UPDATE_INTERVAL
        > previous_count // ROUTINE_UPDATE_INTERVAL
    ):
        all_tasks = data.get_all(conn, user_id)
        new_routine_profile = get_routines(all_tasks, user_id, routine.timezone)
        with conn:
            update_routine_profile(conn, new_routine_profile)

    return saved_tasks
