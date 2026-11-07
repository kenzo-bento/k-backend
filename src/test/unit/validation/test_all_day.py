"""validation.schedule: checks on a proposal's all-day changes."""

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

import data.all_day as all_day_data
from model.all_day import AllDayTaskCreate, InternalAllDayTaskDelete, InternalAllDayTaskUpdate
from model.task import TaskCreate
from schemas.schedule import ScheduleProposal
from validation.schedule import validate_proposal

TODAY = datetime.now(timezone.utc).date()


def validate(user, user_prompt=None, **proposal):
    return asyncio.run(validate_proposal(
        user_id=user.user_id, proposal=ScheduleProposal(**proposal), timezone="UTC", user_prompt=user_prompt,
    ))


def new(day=TODAY + timedelta(days=3), name="Trip", **fields):
    return AllDayTaskCreate(name=name, start_date=day, category="personal", **fields)


@pytest.fixture
def stored(conn, user):
    def make(**fields):
        with conn:
            [task] = all_day_data.create(conn, [new(**fields)], user.user_id)
        return task
    return make


def test_new_all_day_items_never_conflict_with_timed_work(user, make_task, now):
    task = make_task(user.user_id, hours=30, fixed=True)
    day = task.start_time.date()
    result = validate(user, all_day_creates=[new(day, fixed=True)],
                      tasks=[TaskCreate(name="Study", start_time=now + timedelta(hours=50),
                                        end_time=now + timedelta(hours=51), priority=3, fixed=False,
                                        category="work")])
    assert result.valid, result.issues


def test_an_item_running_into_today_is_fine_but_one_over_before_today_is_not(user):
    assert validate(user, all_day_creates=[new(TODAY - timedelta(days=2), end_date=TODAY)]).valid

    result = validate(user, all_day_creates=[new(TODAY - timedelta(days=2), end_date=TODAY - timedelta(days=1))])
    assert not result.valid
    assert "ends before today" in result.issues[0]
    assert result.conflicts == ["Trip would be in the past"]


def test_unknown_ids_are_rejected(user):
    result = validate(user, all_day_updates=[InternalAllDayTaskUpdate(id=999, name="x")],
                      all_day_deletes=[InternalAllDayTaskDelete(all_day_task_id=998)])
    assert result.issues == ["update targets unknown all-day task id 999",
                             "delete targets unknown all-day task id 998"]


def test_updated_and_deleted_or_updated_twice(user, stored):
    item = stored()
    result = validate(user, all_day_updates=[InternalAllDayTaskUpdate(id=item.id, name="a"),
                                             InternalAllDayTaskUpdate(id=item.id, name="b")],
                      all_day_deletes=[InternalAllDayTaskDelete(all_day_task_id=item.id)])
    assert f"all-day task {item.id} is both updated and deleted" in result.issues
    assert f"multiple updates target all-day task {item.id}" in result.issues


def test_dates_are_checked_against_the_stored_ones(user, stored):
    item = stored(end_date=TODAY + timedelta(days=4))
    result = validate(user, all_day_updates=[InternalAllDayTaskUpdate(id=item.id, start_date=TODAY + timedelta(days=6))])
    assert result.issues == [f"all-day task {item.id} would end before it starts"]


def test_moving_into_the_past_is_rejected(user, stored):
    item = stored()
    past = TODAY - timedelta(days=3)
    result = validate(user, all_day_updates=[InternalAllDayTaskUpdate(id=item.id, start_date=past, end_date=past)])
    assert result.issues == [f"all-day task {item.id} would be moved into the past"]


def test_a_flexible_item_can_be_moved_and_removed(user, stored):
    item = stored()
    later = TODAY + timedelta(days=8)
    assert validate(user, all_day_updates=[InternalAllDayTaskUpdate(id=item.id, start_date=later, end_date=later)]).valid
    assert validate(user, all_day_deletes=[InternalAllDayTaskDelete(all_day_task_id=item.id)]).valid


def test_a_fixed_item_moves_or_goes_only_when_the_user_asked(user, stored):
    item = stored(fixed=True)
    later = TODAY + timedelta(days=8)
    move = dict(id=item.id, start_date=later, end_date=later)

    result = validate(user, "plan my week", all_day_updates=[InternalAllDayTaskUpdate(**move)])
    assert not result.valid and "is fixed" in result.issues[0]

    # A quote the user never said doesn't count.
    result = validate(user, "plan my week", all_day_updates=[InternalAllDayTaskUpdate(
        **move, user_requested=True, source_text="move my trip")])
    assert not result.valid

    assert validate(user, "please move my trip to next week", all_day_updates=[InternalAllDayTaskUpdate(
        **move, user_requested=True, source_text="move my trip")]).valid

    assert not validate(user, "x", all_day_deletes=[InternalAllDayTaskDelete(all_day_task_id=item.id)]).valid
    assert validate(user, "cancel the trip", all_day_deletes=[InternalAllDayTaskDelete(
        all_day_task_id=item.id, user_requested=True, source_text="cancel the trip")]).valid


def test_completing_or_renaming_a_fixed_item_needs_no_quote(user, stored):
    item = stored(fixed=True)
    assert validate(user, all_day_updates=[InternalAllDayTaskUpdate(id=item.id, completed=True)]).valid
    assert validate(user, all_day_updates=[InternalAllDayTaskUpdate(id=item.id, name="Boston")]).valid
