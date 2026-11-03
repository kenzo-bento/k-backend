"""Run the scheduler or schedulers a characterized request needs.

Individual tasks and recurring series have separate agents. The
characterizer's ``recurring`` field picks them: ``"no"`` runs only the task
scheduler, ``"yes"`` only the recurring scheduler, and ``"both"`` runs the
two in parallel. Their parts are combined into one ScheduleProposal, so the
validator, the reviewer and the writer see a single proposal either way.
"""

import asyncio
import logging
from datetime import datetime

from agents.recurring_scheduler import recurring_scheduler_agent
from agents.scheduler import scheduler_agent
from helper.json import to_json
from helper.time import resolve_timezone
from schemas.characterized_request import CharacterizedRequest
from schemas.schedule import RecurringProposal, ScheduleProposal, TaskProposal

logger = logging.getLogger(__name__)


def _shared_context(characterized, profile_summary, feedback) -> str:
    return f"""
    User's characterized request:
    {to_json(characterized)}

    Current behavioral profile:
    {profile_summary}

    Feedback from previous review attempts:
    {feedback or "None. This is the initial attempt."}
    """


async def _invoke(agent, prompt: str, user_id, tz_name):
    result = await agent.ainvoke(
        {"messages": [{"role": "user", "content": prompt}]},
        context={"user_id": str(user_id), "timezone": tz_name},
    )
    return result.get("structured_response")


async def run_task_scheduler(user_id, characterized, profile_summary, feedback, tz_name):
    """Ask the task scheduler for its TaskProposal (or whatever it returned)."""
    prompt = _shared_context(characterized, profile_summary, feedback) + """
    Propose the required changes to individual tasks.

    Return a TaskProposal containing:
    - tasks: new TaskCreate objects
    - updates: InternalTaskUpdate objects for existing tasks
    - deletes: InternalTaskDelete objects for tasks to remove
    - occurrence_moves: OccurrenceMove objects for single occurrences of a
      recurring series, each with a short reason
    - occurrence_cancels: OccurrenceCancel objects, each with a reason
    Every update and delete must use the target task's real id, and every
    occurrence change a real recurring_task_id and occurrence_date from the
    task tools; never invent them.

    Fixed occurrences are untouchable unless the user explicitly asked to
    change that one: then set user_requested and quote their exact words in
    source_text. A flexible occurrence that conflicts with work that has to
    happen then may be moved, one occurrence at a time.

    Recurring series are handled by a separate recurring scheduler: do not
    create tasks for series this request sets up, and do not schedule other
    work at the times it gives for them.

    Use your tools to inspect task history, availability,
    validate constraints, and score the proposal.

    Do not modify the database. Return only the proposal.
    """
    return await _invoke(scheduler_agent, prompt, user_id, tz_name)


async def run_recurring_scheduler(user_id, characterized, profile_summary, feedback, tz_name):
    """Ask the recurring scheduler for its RecurringProposal (or whatever it returned)."""
    today = datetime.now(resolve_timezone(tz_name)).date()
    prompt = _shared_context(characterized, profile_summary, feedback) + f"""
    Today is {today.strftime("%A")} {today.isoformat()} in the user's
    timezone, {tz_name}.

    Propose the required changes to recurring series.

    Return a RecurringProposal containing:
    - recurring_creates: new RecurringTaskCreate rules
    - recurring_updates: InternalRecurringTaskUpdate objects for existing
      series the user changes as a whole
    - recurring_deletes: InternalRecurringTaskDelete objects for series the
      user ends entirely
    Call get_recurring_tasks first; every update and delete must use a real
    recurring task id from it. Never invent ids.

    Individual tasks, including single occurrences of a series, are handled
    by a separate task scheduler: do not propose them.

    Do not modify the database. Return only the proposal.
    """
    return await _invoke(recurring_scheduler_agent, prompt, user_id, tz_name)


async def run_scheduler(
    user_id,
    characterized: CharacterizedRequest,
    profile_summary,
    feedback,
    tz_name,
) -> ScheduleProposal | None:
    """Run the scheduler(s) ``characterized.recurring`` calls for and
    combine their parts.

    Returns None if any scheduler that ran didn't return a valid proposal,
    so the feedback loop retries the attempt.
    """
    route = characterized.recurring
    runs_tasks = route in ("no", "both")
    runs_recurring = route in ("yes", "both")

    calls = []
    if runs_tasks:
        calls.append(run_task_scheduler(user_id, characterized, profile_summary, feedback, tz_name))
    if runs_recurring:
        calls.append(run_recurring_scheduler(user_id, characterized, profile_summary, feedback, tz_name))

    # Both at once for "both"; neither sees the other's proposal.
    results = await asyncio.gather(*calls)

    tasks = results.pop(0) if runs_tasks else None
    recurring = results.pop(0) if runs_recurring else None

    if runs_tasks and not isinstance(tasks, TaskProposal):
        logger.warning("Task scheduler returned no valid TaskProposal: %r", tasks)
        return None
    if runs_recurring and not isinstance(recurring, RecurringProposal):
        logger.warning("Recurring scheduler returned no valid RecurringProposal: %r", recurring)
        return None

    return ScheduleProposal.combine(tasks, recurring)
