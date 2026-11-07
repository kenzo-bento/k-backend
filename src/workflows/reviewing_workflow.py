"""Run the reviewer on a proposal that already passed validation.

The reviewer gets the data it needs in its prompt instead of tools to
fetch it: the proposal, and a digest of the user's schedule on the days
the proposal touches (one day either side), in local time. Fetching the
whole schedule with tools cost Haiku hundreds of thousands of tokens per
review; the digest is a few thousand.
"""

from datetime import date, datetime, timedelta

import data.all_day as all_day_data
import data.recurring as recurring_data
import data.task as task_data
from agents.reviewer import reviewer_agent
from data import get_db
from data.task import request_to_utc, stored_to_utc
from helper.json import to_json
from helper.time import describe_now, resolve_timezone
from schemas.schedule import ScheduleProposal
from workflows.schedule_digest import local_date, render

# Recurring changes are shown for their next occurrences in this window.
SERIES_HORIZON = timedelta(days=14)
# Days in the digest at most, earliest first; enough for any one request.
MAX_DAYS = 21


def _weekdays(day_of_week: int, start: date, end: date, first: date | None = None,
              last: date | None = None) -> list[date]:
    """Dates in ``start``..``end`` falling on ``day_of_week`` (0 = Monday),
    within the series' own ``first``..``last`` dates."""
    days = []
    day = start
    while day <= end:
        if day.weekday() == day_of_week and (first is None or day >= first) and (last is None or day <= last):
            days.append(day)
        day += timedelta(days=1)
    return days


def affected_days(proposal: ScheduleProposal, stored: dict, rules: dict, tz, today: date,
                  all_day: dict | None = None) -> list[date]:
    """The local days the proposal touches, one day either side, earliest
    first and at most ``MAX_DAYS``. ``stored`` maps task id to Task,
    ``rules`` recurring task id to RecurringTask and ``all_day`` all-day
    id to AllDayTask. An all-day item touches its first and last days."""
    all_day = all_day or {}
    horizon = today + SERIES_HORIZON
    touched: set[date] = set()

    def add(moment):
        if moment is not None:
            touched.add(local_date(request_to_utc(moment, tz), tz))

    for task in proposal.tasks:
        add(task.start_time)
        add(task.end_time)
    for update in proposal.updates:
        add(update.start_time)
        add(update.end_time)
        if update.id in stored:
            touched.add(local_date(stored_to_utc(stored[update.id].start_time), tz))
    for move in proposal.occurrence_moves:
        touched.add(move.occurrence_date)
        add(move.new_start_time)
    for cancel in proposal.occurrence_cancels:
        touched.add(cancel.occurrence_date)
    for create in proposal.recurring_creates:
        touched.update(_weekdays(create.day_of_week, today, horizon, create.start_date, create.end_date))
    for update in proposal.recurring_updates:
        rule = rules.get(update.id)
        if rule is not None:
            touched.update(_weekdays(rule.day_of_week, today, horizon, rule.start_date, rule.end_date))
        if update.day_of_week is not None:
            touched.update(_weekdays(update.day_of_week, today, horizon))
    for delete in proposal.recurring_deletes:
        rule = rules.get(delete.recurring_task_id)
        if rule is not None:
            touched.update(_weekdays(rule.day_of_week, today, horizon, rule.start_date, rule.end_date))

    for create in proposal.all_day_creates:
        touched.update({create.start_date, create.end_date})
    for update in proposal.all_day_updates:
        touched.update(day for day in (update.start_date, update.end_date) if day is not None)
        if update.id in all_day:
            touched.update({all_day[update.id].start_date, all_day[update.id].end_date})
    for delete in proposal.all_day_deletes:
        if delete.all_day_task_id in all_day:
            item = all_day[delete.all_day_task_id]
            touched.update({item.start_date, item.end_date})

    days = {day + timedelta(days=offset) for day in touched for offset in (-1, 0, 1)}
    return sorted(days)[:MAX_DAYS]


def _markers(proposal: ScheduleProposal) -> dict:
    """What the proposal does to existing items, keyed like the items."""
    marks = {}
    for update in proposal.updates:
        marks[("task", update.id)] = "changed by proposal"
    for delete in proposal.deletes:
        marks[("task", delete.task_id)] = "deleted by proposal"
    for move in proposal.occurrence_moves:
        marks[("occurrence", move.recurring_task_id, move.occurrence_date)] = "moved by proposal"
    for cancel in proposal.occurrence_cancels:
        marks[("occurrence", cancel.recurring_task_id, cancel.occurrence_date)] = "cancelled by proposal"
    for update in proposal.recurring_updates:
        marks[("series", update.id)] = "series changed by proposal"
    for delete in proposal.recurring_deletes:
        marks[("series", delete.recurring_task_id)] = "series ended by proposal"
    for update in proposal.all_day_updates:
        marks[("all_day", update.id)] = "changed by proposal"
    for delete in proposal.all_day_deletes:
        marks[("all_day", delete.all_day_task_id)] = "deleted by proposal"
    return marks


def build_digest(user_id: int, tz_name: str, proposal: ScheduleProposal) -> str:
    """The user's current schedule on the days ``proposal`` touches, as
    plain lines grouped by local day."""
    tz = resolve_timezone(tz_name)
    today = datetime.now(tz).date()

    conn = get_db()
    try:
        stored = {task.id: task for task in task_data.get_all(conn, user_id)}
        rules = {rule.id: rule for rule in recurring_data.get_all(conn, user_id)}
        all_day = {item.id: item for item in all_day_data.get_all(conn, user_id)}
        days = affected_days(proposal, stored, rules, tz, today, all_day)
        if not days:
            return "(The proposal touches no days.)"
        return render(conn, user_id, tz, days, _markers(proposal))
    finally:
        conn.close()


async def run_reviewer(prompt, profile_summary, proposal, feedback, user_id, tz_name):
    digest = build_digest(user_id, tz_name, proposal)

    reviewer_prompt = f"""
    Review this scheduling proposal independently.

    Now: {describe_now(tz_name)}.

    User's original request:
    {prompt}

    Behavioral profile findings:
    {profile_summary}

    The proposal. Times without a UTC offset are the user's local time
    ({tz_name}):
    {to_json(proposal)}

    The user's schedule as it is now, on every day the proposal touches and
    one day either side, in local time ({tz_name}). This is the authoritative
    existing state; items the proposal changes are marked. Days not listed
    are unaffected.
    {digest}

    The deterministic validator has already passed this proposal: nothing
    overlaps, no fixed commitment moves without the user asking, and every
    id is real. Focus on meals, buffers, workload, deadlines and quality.

    Feedback from previous attempts:
    {feedback or "None."}

    Return a ReviewResult with:
    - approved
    - hard_constraint_violations
    - quality_issues
    - recommendations
    - overall_assessment
    """

    reviewer_result = await reviewer_agent.ainvoke(
        {"messages": [{"role": "user", "content": reviewer_prompt}]},
        context={"user_id": str(user_id), "timezone": tz_name},
    )

    return reviewer_result.get("structured_response")
