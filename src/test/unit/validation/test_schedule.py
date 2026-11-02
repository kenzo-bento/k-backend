"""validation.schedule.validate_proposal: deterministic hard-constraint checks."""

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from model.task import InternalTaskUpdate, TaskCreate
from schemas.schedule import ScheduleProposal
from validation.schedule import validate_proposal


def validate(user, timezone=None, **proposal):
    return asyncio.run(validate_proposal(
        user_id=user.user_id, proposal=ScheduleProposal(**proposal), timezone=timezone,
    ))


@pytest.fixture
def at(now):
    """Instant ``hours`` from now."""
    return lambda hours: now + timedelta(hours=hours)


def new(at, start, end, name="New", fixed=False):
    return TaskCreate(name=name, start_time=at(start), end_time=at(end),
                      priority=3, fixed=fixed, category="work")


def move(task_id, at, start, end, fixed=False):
    return InternalTaskUpdate(id=task_id, start_time=at(start), end_time=at(end), fixed=fixed)


def test_empty_proposal_is_valid(user):
    assert validate(user).valid


def test_new_task_in_free_time_is_valid(user, make_task, at):
    make_task(user.user_id, hours=10)
    assert validate(user, tasks=[new(at, 12, 13)]).valid


def test_back_to_back_is_not_an_overlap(user, make_task, at):
    make_task(user.user_id, hours=10, length=1)  # 10-11
    assert validate(user, tasks=[new(at, 11, 12), new(at, 9, 10)]).valid


def test_new_task_overlapping_an_existing_task(user, make_task, at):
    existing = make_task(user.user_id, hours=10, length=2)

    result = validate(user, tasks=[new(at, 11, 13, name="Study")])

    assert not result.valid
    assert result.issues == [f"new task[0] (Study) overlaps task {existing.id}"]


def test_new_task_overlapping_a_fixed_commitment_is_named_as_such(user, make_task, at):
    existing = make_task(user.user_id, hours=10, fixed=True)
    result = validate(user, tasks=[new(at, 10, 11)])
    assert result.issues == [f"new task[0] (New) overlaps fixed commitment {existing.id}"]


def test_new_task_fully_containing_an_existing_task(user, make_task, at):
    make_task(user.user_id, hours=10, length=1)
    assert not validate(user, tasks=[new(at, 9, 12)]).valid


def test_new_tasks_overlapping_each_other(user, at):
    result = validate(user, tasks=[new(at, 10, 12), new(at, 11, 13)])
    assert result.issues == ["new task[0] overlaps new task[1]"]


def test_completed_tasks_do_not_block(user, make_task, at, conn):
    from model.task import TaskUpdate
    import data.task as task_data
    done = make_task(user.user_id, hours=10)
    with conn:
        task_data.modify(conn, done.id, TaskUpdate(completed=True, fixed=False), user.user_id)

    assert validate(user, tasks=[new(at, 10, 11)]).valid


def test_other_users_tasks_do_not_block(make_user, make_task, at):
    alice, bob = make_user(), make_user()
    make_task(bob.user_id, hours=10)
    assert validate(alice, tasks=[new(at, 10, 11)]).valid


def test_moving_a_task_out_of_the_way_makes_room(user, make_task, at):
    existing = make_task(user.user_id, hours=10)
    assert validate(user, tasks=[new(at, 10, 11)], updates=[move(existing.id, at, 14, 15)]).valid


def test_moved_task_overlapping_another_task(user, make_task, at):
    first = make_task(user.user_id, hours=10)
    second = make_task(user.user_id, hours=14)

    result = validate(user, updates=[move(first.id, at, 14.5, 15.5)])

    assert result.issues == [f"task {first.id} would overlap task {second.id}"]


def test_two_moved_tasks_colliding_are_reported_once(user, make_task, at):
    first = make_task(user.user_id, hours=10)
    second = make_task(user.user_id, hours=12)

    result = validate(user, updates=[move(first.id, at, 20, 21), move(second.id, at, 20.5, 21.5)])

    assert len(result.issues) == 1


def test_moving_a_fixed_task_is_rejected(user, make_task, at):
    fixed = make_task(user.user_id, hours=10, fixed=True)
    result = validate(user, updates=[move(fixed.id, at, 12, 13, fixed=True)])
    assert f"task {fixed.id} is fixed and must keep the time the user asked for" in result.issues


def test_unfixing_a_task_to_move_it_is_rejected(user, make_task, at):
    fixed = make_task(user.user_id, hours=10, fixed=True)
    assert not validate(user, updates=[move(fixed.id, at, 12, 13, fixed=False)]).valid


def test_fixing_a_task_without_moving_it_is_fine(user, make_task, at):
    task = make_task(user.user_id, hours=10)
    assert validate(user, updates=[InternalTaskUpdate(id=task.id, fixed=True)]).valid


def test_unknown_task_id(user):
    result = validate(user, updates=[InternalTaskUpdate(id=999, name="x", fixed=False)])
    assert result.issues == ["update targets unknown task id 999"]


def test_another_users_task_id_is_unknown(make_user, make_task):
    alice, bob = make_user(), make_user()
    bobs = make_task(bob.user_id)
    assert not validate(alice, updates=[InternalTaskUpdate(id=bobs.id, name="x", fixed=False)]).valid


def test_multiple_updates_to_one_task(user, make_task, at):
    task = make_task(user.user_id, hours=10)
    result = validate(user, updates=[move(task.id, at, 20, 21), move(task.id, at, 22, 23)])
    assert f"multiple updates target task {task.id}" in result.issues


def test_update_that_ends_before_it_starts(user, make_task, at):
    task = make_task(user.user_id, hours=10, length=1)
    result = validate(user, updates=[InternalTaskUpdate(id=task.id, end_time=at(9), fixed=False)])
    assert f"task {task.id} would end at or before it starts" in result.issues


def test_offset_less_times_are_read_in_the_users_timezone(user, conn):
    import data.task as task_data
    # Existing task at 15:00-16:00 UTC, which is 10:00-11:00 in New York (EST).
    stored_start = datetime(2027, 1, 15, 15, 0, tzinfo=ZoneInfo("UTC"))
    with conn:
        task_data.create(conn, [TaskCreate(name="Call", start_time=stored_start,
                                           end_time=stored_start + timedelta(hours=1),
                                           priority=3, fixed=True, category="work")], user.user_id)
    local_ten = datetime(2027, 1, 15, 10, 0)
    proposal = {"tasks": [TaskCreate(name="Clash", start_time=local_ten,
                                     end_time=local_ten + timedelta(hours=1),
                                     priority=3, fixed=False, category="work")]}

    assert not validate(user, "America/New_York", **proposal).valid
    assert validate(user, "UTC", **proposal).valid
