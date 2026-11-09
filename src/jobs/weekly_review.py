import logging
from datetime import datetime, timedelta, timezone

import data.evaluation as evaluation_data
import data.profile as profile_data
import data.task as task_data
import data.user as user_data
from agents.judge import judge_agent
from data import get_db
from error import Missing
from helper.json import to_json
from helper.time import resolve_timezone
from metrics.metrics import evaluate_schedule
from model.task import CalendarItem
from service.calendar import as_task
import service.recurring as recurring_service
from model.evaluation import WeeklyEvaluationCreate
from model.profile import ProfilerUpdate
from jobs.profiling_workflow import run_profiler

logger = logging.getLogger(__name__)


async def review_all_users() -> dict[str, int]:
    """Run ``evaluate_previous_week`` for every user; the weekly scheduled job.

    Users are reviewed one at a time. One user's failure is logged and does
    not stop the others. Returns how many reviews succeeded and failed.
    """
    conn = get_db()
    try:
        user_ids = [user.user_id for user in user_data.get_all(conn)]
    finally:
        conn.close()

    counts = {"reviewed": 0, "failed": 0}

    for user_id in user_ids:
        try:
            await evaluate_previous_week(user_id)
            counts["reviewed"] += 1
        except Exception:
            logger.exception("Weekly review failed for user %s", user_id)
            counts["failed"] += 1

    logger.info("Weekly review: %s", counts)

    return counts


async def evaluate_previous_week(user_id: int) -> int:
    """Evaluate the user's past seven days and store the evaluation.

    Runs on its own connections, outside any request. The database is
    read before and written after the judge runs, so no connection is held
    while the model works. Returns the stored evaluation's id.
    """
    # 1-2. Retrieve the previous week's tasks, the profile and the timezone.
    conn = get_db()
    try:
        tasks = task_data.get_previous_week(conn, user_id)
        # Recurring occurrences aren't stored; expand last week's, completed
        # ones included, so the review sees them like tasks.
        now = datetime.now(timezone.utc)
        tasks += [
            as_task(CalendarItem.from_occurrence(o))
            for o in recurring_service.expand(conn, user_id, now - timedelta(days=7), now)
        ]
        timezone_name = user_data.get_one_by_id(conn, user_id).timezone
        try:
            profile = profile_data.get(conn, user_id)
        except Missing:
            profile = None
        import service.memory as memory_service
        memories = memory_service.profiler_context(conn, user_id)
    finally:
        conn.close()

    # get_previous_week covers the seven days up to now, so the metrics
    # score the seven local days starting a week ago.
    week_ago = datetime.now(timezone.utc) - timedelta(days=7)
    week_start = week_ago.astimezone(resolve_timezone(timezone_name)).date()

    # 3. Calculate deterministic metrics.
    metrics = evaluate_schedule(
        tasks,
        profile=profile,
        timezone=timezone_name,
        week_start=week_start,
    )

    # 4. Run the LLM judge, grounded in the metrics.
    evaluation = await _judge(user_id, timezone_name, tasks, profile, metrics)

    # 5. Pass the evaluation and current profile to the profiler, which
    # returns schedule fields and rewritten model_notes. Fields it left
    # null are dropped so they keep their stored values.
    new_update = await run_profiler(user_id = user_id, weekly_evaluations = evaluation, profile = profile,
                                    memories = memories)
    new_update = ProfilerUpdate(**new_update.model_dump(exclude_none = True))
    if new_update.model_fields_set:
        conn = get_db()
        try:
            with conn:
                _ = profile_data.modify(conn, new_update, user_id)
        finally:
            conn.close()

    # 6. Persist results.
    conn = get_db()
    try:
        with conn:
            return evaluation_data.create(conn, user_id, evaluation)
    finally:
        conn.close()


async def _judge(user_id, timezone_name, tasks, profile, metrics) -> WeeklyEvaluationCreate:
    content = f"""
Evaluate how well the scheduler planned this user's past week.

User timezone: {timezone_name}
Week evaluated: the seven days starting {metrics.week_start}

Tasks from the past week (times are UTC):
{to_json([task.model_dump(mode="json") for task in tasks])}

User profile:
{to_json(profile) if profile else "No profile recorded."}

Deterministic metrics (each 1-100, null when not measurable), with the
figures behind them:
{to_json(metrics)}

Use the deterministic metrics as evidence, not as the answer: explain
them, and adjust your scores where the task data shows something they
miss. If the week has too little data for a reliable evaluation, say so
with insufficient_evidence and a low confidence.
"""

    result = await judge_agent.ainvoke(
        {"messages": [{"role": "user", "content": content}]},
        context={"user_id": str(user_id), "timezone": timezone_name},
    )

    evaluation = result.get("structured_response")

    if not isinstance(evaluation, WeeklyEvaluationCreate):
        raise RuntimeError("The judge did not return a valid WeeklyEvaluationCreate.")

    return evaluation
