"""workflows.reviewing_workflow: the reviewer gets a digest, not tools."""

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest

import workflows.reviewing_workflow as reviewing
from model.task import InternalTaskUpdate, RecurringTaskCreate, TaskCreate
from schemas.schedule import ScheduleProposal

UTC = timezone.utc
TODAY = date(2027, 1, 4)  # a Monday


def at(day, hour):
    return datetime.combine(day, time(hour), tzinfo=UTC)


def new_task(day, hour):
    return TaskCreate(name="Study", start_time=at(day, hour), end_time=at(day, hour + 1),
                      priority=3, fixed=False, category="work")


def test_days_cover_each_change_and_a_day_either_side():
    proposal = ScheduleProposal(tasks=[new_task(TODAY + timedelta(days=2), 9)])
    days = reviewing.affected_days(proposal, {}, {}, UTC, TODAY)
    assert days == [TODAY + timedelta(days=d) for d in (1, 2, 3)]


def test_a_moved_task_covers_its_old_and_new_day():
    stored = {5: SimpleNamespace(start_time=at(TODAY, 9))}
    update = InternalTaskUpdate(id=5, start_time=at(TODAY + timedelta(days=4), 9),
                                end_time=at(TODAY + timedelta(days=4), 10), fixed=False)
    days = reviewing.affected_days(ScheduleProposal(updates=[update]), stored, {}, UTC, TODAY)
    assert TODAY in days and TODAY + timedelta(days=4) in days


def test_a_new_series_covers_its_next_two_weeks_and_is_capped():
    lab = RecurringTaskCreate(title="Lab", day_of_week=2, start_time=time(19), end_time=time(21),
                              fixed=True, start_date=TODAY, category="work", timezone="UTC")
    days = reviewing.affected_days(ScheduleProposal(recurring_creates=[lab]), {}, {}, UTC, TODAY)
    wednesdays = [d for d in days if d.weekday() == 2]
    assert wednesdays == [date(2027, 1, 6), date(2027, 1, 13)]

    many = ScheduleProposal(tasks=[new_task(TODAY + timedelta(days=3 * i), 9) for i in range(20)])
    assert len(reviewing.affected_days(many, {}, {}, UTC, TODAY)) == reviewing.MAX_DAYS


def test_digest_lists_the_affected_days_and_marks_changed_items(user, make_task, now):
    existing = make_task(user.user_id, name="Essay", hours=30)
    other = make_task(user.user_id, name="Far away", hours=24 * 20)
    day = existing.start_time.astimezone(UTC).date()
    update = InternalTaskUpdate(id=existing.id, start_time=existing.start_time + timedelta(hours=2),
                                end_time=existing.end_time + timedelta(hours=2), fixed=False)

    digest = reviewing.build_digest(user.user_id, "UTC", ScheduleProposal(updates=[update]))

    assert f"{day:%a %Y-%m-%d}" in digest
    assert f'task {existing.id} "Essay" (flexible, work, priority 3)  [changed by proposal]' in digest
    assert "Far away" not in digest and f"task {other.id} " not in digest


def test_the_reviewer_is_asked_with_the_digest_in_its_prompt(user, make_task, monkeypatch):
    make_task(user.user_id, name="Essay", hours=30)
    seen = {}

    async def ainvoke(request, context):
        seen["prompt"] = request["messages"][0]["content"]
        return {"structured_response": "review"}

    monkeypatch.setattr(reviewing, "reviewer_agent", SimpleNamespace(ainvoke=ainvoke))
    proposal = ScheduleProposal(tasks=[new_task((datetime.now(UTC) + timedelta(hours=30)).date(), 6)])

    assert asyncio.run(reviewing.run_reviewer("plan", "profile", proposal, [], user.user_id, "UTC")) == "review"
    assert '"Essay"' in seen["prompt"]
    assert "already passed this proposal" in seen["prompt"]
    assert "Now: " in seen["prompt"]
