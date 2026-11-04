"""validation.schedule.validate_proposal: deterministic hard-constraint checks."""

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from model.task import InternalTaskUpdate, TaskCreate
from schemas.schedule import ScheduleProposal
from validation.schedule import validate_proposal


def validate(user, timezone=None, user_prompt=None, **proposal):
    return asyncio.run(validate_proposal(
        user_id=user.user_id, proposal=ScheduleProposal(**proposal), timezone=timezone,
        user_prompt=user_prompt,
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


# --- deletes ------------------------------------------------------------------

from datetime import date, time, timezone as dt_timezone

import service.recurring as recurring_service
from model.task import (
    InternalRecurringTaskDelete,
    InternalRecurringTaskUpdate,
    InternalTaskDelete,
    OccurrenceCancel,
    OccurrenceMove,
    RecurringTaskCreate,
)


def test_delete_of_an_unknown_task(user):
    result = validate(user, deletes=[InternalTaskDelete(task_id=999)])
    assert result.issues == ["delete targets unknown task id 999"]


def test_task_updated_and_deleted(user, make_task, at):
    task = make_task(user.user_id, hours=10)
    result = validate(user, updates=[move(task.id, at, 12, 13)], deletes=[InternalTaskDelete(task_id=task.id)])
    assert result.issues == [f"task {task.id} is both updated and deleted"]


def test_a_deleted_task_frees_its_time(user, make_task, at):
    task = make_task(user.user_id, hours=10)
    assert validate(user, tasks=[new(at, 10, 11)], deletes=[InternalTaskDelete(task_id=task.id)]).valid


# --- recurring occurrences, expanded from their rules ---------------------------

def tomorrow():
    return datetime.now(dt_timezone.utc).date() + timedelta(days=1)


def utc(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute), tzinfo=dt_timezone.utc)


def series(**fields):
    """Weekly from tomorrow, 18:00-19:00 UTC."""
    values = dict(title="Gym", day_of_week=tomorrow().weekday(), start_time=time(18), end_time=time(19),
                  fixed=False, start_date=tomorrow(), category="personal", timezone="UTC")
    values.update(fields)
    return RecurringTaskCreate(**values)


@pytest.fixture
def make_series(conn, user):
    def make(**fields):
        with conn:
            [rule] = recurring_service.create(conn, user.user_id, [series(**fields)])
        return rule
    return make


def task_on(day, start_hour, end_hour, name="Study"):
    return TaskCreate(name=name, start_time=utc(day, start_hour), end_time=utc(day, end_hour),
                      priority=3, fixed=False, category="work")


def occ(rule, day):
    return f"occurrence of recurring task {rule.id} ({rule.title}) on {day.isoformat()}"


def test_new_task_overlapping_an_occurrence(user, make_series):
    gym = make_series()
    result = validate(user, tasks=[task_on(tomorrow(), 18, 20)])
    assert result.issues == [f"new task[0] (Study) overlaps {occ(gym, tomorrow())}"]


def test_occurrences_block_time_far_ahead(user, make_series):
    gym = make_series()
    in_a_year = tomorrow() + timedelta(weeks=52)
    result = validate(user, tasks=[task_on(in_a_year, 18, 19)])
    assert result.issues == [f"new task[0] (Study) overlaps {occ(gym, in_a_year)}"]


def test_cancelled_and_completed_occurrences_dont_block(user, make_series, conn):
    gym = make_series()
    with conn:
        recurring_service.apply_cancel(conn, user.user_id, gym.id, tomorrow())
        recurring_service.apply_complete(conn, user.user_id, gym.id, tomorrow() + timedelta(days=7))
    assert validate(user, tasks=[task_on(tomorrow(), 18, 19),
                                 task_on(tomorrow() + timedelta(days=7), 18, 19)]).valid


def test_a_moved_occurrence_blocks_its_new_time(user, make_series, conn):
    gym = make_series()
    with conn:
        recurring_service.apply_move(conn, user.user_id, gym.id, tomorrow(), utc(tomorrow(), 7), utc(tomorrow(), 8))
    assert validate(user, tasks=[task_on(tomorrow(), 18, 19)]).valid
    result = validate(user, tasks=[task_on(tomorrow(), 7, 8)])
    assert result.issues == [f"new task[0] (Study) overlaps {occ(gym, tomorrow())}"]


# --- moving and cancelling single occurrences -----------------------------------

def move_occurrence(rule, day, start, end, **fields):
    return OccurrenceMove(recurring_task_id=rule.id, occurrence_date=day,
                          new_start_time=start, new_end_time=end, reason="conflict", **fields)


def test_a_flexible_occurrence_can_be_moved_out_of_a_conflict(user, make_series):
    gym = make_series()
    result = validate(
        user,
        tasks=[task_on(tomorrow(), 18, 19, name="Exam review")],
        occurrence_moves=[move_occurrence(gym, tomorrow(), utc(tomorrow(), 7), utc(tomorrow(), 8))],
    )
    assert result.valid


def test_a_moved_occurrence_is_checked_like_a_task(user, make_series, make_task, now):
    gym = make_series()
    blocker = make_task(user.user_id, hours=(utc(tomorrow(), 7) - now).total_seconds() / 3600)
    result = validate(user, occurrence_moves=[
        move_occurrence(gym, tomorrow(), blocker.start_time, blocker.end_time)])
    assert result.issues == [f"moved {occ(gym, tomorrow())} overlaps task {blocker.id}"]


def test_agents_cannot_move_or_cancel_a_fixed_occurrence_on_their_own(user, make_series):
    lecture = make_series(title="Lecture", fixed=True)
    result = validate(
        user,
        user_prompt="schedule my exam review",
        occurrence_moves=[move_occurrence(lecture, tomorrow(), utc(tomorrow(), 7), utc(tomorrow(), 8))],
        occurrence_cancels=[OccurrenceCancel(recurring_task_id=lecture.id,
                                             occurrence_date=tomorrow() + timedelta(days=7), reason="busy")],
    )
    assert result.issues == [
        f"occurrence of recurring task {lecture.id} on {tomorrow().isoformat()} belongs to a fixed series and "
        "can only be moved when the user asked for it: set user_requested and quote the user's words in source_text",
        f"occurrence of recurring task {lecture.id} on {(tomorrow() + timedelta(days=7)).isoformat()} belongs to a "
        "fixed series and can only be cancelled when the user asked for it: set user_requested and quote the "
        "user's words in source_text",
    ]


def test_claiming_a_user_request_needs_a_real_quote(user, make_series):
    lecture = make_series(title="Lecture", fixed=True)
    cancel = OccurrenceCancel(recurring_task_id=lecture.id, occurrence_date=tomorrow(), reason="asked",
                              user_requested=True, source_text="skip my lecture tomorrow")
    result = validate(user, user_prompt="schedule my exam review", occurrence_cancels=[cancel])
    assert not result.valid


def test_a_user_request_lets_a_fixed_occurrence_change(user, make_series):
    lecture = make_series(title="Lecture", fixed=True)
    cancel = OccurrenceCancel(recurring_task_id=lecture.id, occurrence_date=tomorrow(), reason="asked",
                              user_requested=True, source_text="Skip my lecture tomorrow")
    assert validate(user, user_prompt="Please   skip my lecture   tomorrow, I'm sick.",
                    occurrence_cancels=[cancel]).valid


def test_an_occurrence_needs_a_real_date_of_the_users_series(user, make_series, make_user):
    gym = make_series()
    result = validate(user, occurrence_cancels=[
        OccurrenceCancel(recurring_task_id=gym.id, occurrence_date=tomorrow() + timedelta(days=1), reason="x"),
        OccurrenceCancel(recurring_task_id=999, occurrence_date=tomorrow(), reason="x"),
    ])
    assert result.issues == [
        f"recurring task {gym.id} has no occurrence on {(tomorrow() + timedelta(days=1)).isoformat()}",
        "cancel targets unknown recurring task id 999",
    ]


def test_an_occurrence_changed_twice(user, make_series):
    gym = make_series()
    result = validate(
        user,
        occurrence_moves=[move_occurrence(gym, tomorrow(), utc(tomorrow(), 7), utc(tomorrow(), 8))],
        occurrence_cancels=[OccurrenceCancel(recurring_task_id=gym.id, occurrence_date=tomorrow(), reason="x")],
    )
    assert result.issues == [f"occurrence of recurring task {gym.id} on {tomorrow().isoformat()} is moved or cancelled more than once"]


def test_a_cancelled_occurrence_cannot_be_moved(user, make_series, conn):
    gym = make_series()
    with conn:
        recurring_service.apply_cancel(conn, user.user_id, gym.id, tomorrow())
    result = validate(user, occurrence_moves=[move_occurrence(gym, tomorrow(), utc(tomorrow(), 7), utc(tomorrow(), 8))])
    assert result.issues == [f"occurrence of recurring task {gym.id} on {tomorrow().isoformat()} is cancelled; it can't be moved"]


def test_occurrences_of_a_deleted_series_cannot_be_changed(user, make_series):
    gym = make_series()
    result = validate(user,
                      recurring_deletes=[InternalRecurringTaskDelete(recurring_task_id=gym.id)],
                      occurrence_cancels=[OccurrenceCancel(recurring_task_id=gym.id, occurrence_date=tomorrow(), reason="x")])
    assert result.issues == [f"recurring task {gym.id} is deleted; don't also cancel its occurrences"]


# --- series changes ---------------------------------------------------------------

def test_unknown_recurring_task_ids(user):
    result = validate(user,
                      recurring_updates=[InternalRecurringTaskUpdate(id=998, title="x")],
                      recurring_deletes=[InternalRecurringTaskDelete(recurring_task_id=999)])
    assert result.issues == ["targets unknown recurring task id 998", "targets unknown recurring task id 999"]


def test_another_users_recurring_task_is_unknown(make_user, conn):
    alice, bob = make_user("alice"), make_user("bob")
    with conn:
        [rule] = recurring_service.create(conn, alice.user_id, [series()])
    result = validate(bob, recurring_deletes=[InternalRecurringTaskDelete(recurring_task_id=rule.id)])
    assert result.issues == [f"targets unknown recurring task id {rule.id}"]


def test_recurring_task_updated_and_deleted(user, make_series):
    gym = make_series()
    result = validate(user,
                      recurring_updates=[InternalRecurringTaskUpdate(id=gym.id, title="Swim")],
                      recurring_deletes=[InternalRecurringTaskDelete(recurring_task_id=gym.id)])
    assert result.issues == [f"recurring task {gym.id} is both updated and deleted"]


def test_recurring_task_targeted_twice(user, make_series):
    gym = make_series()
    result = validate(user,
                      recurring_updates=[InternalRecurringTaskUpdate(id=gym.id, title="Swim"),
                                         InternalRecurringTaskUpdate(id=gym.id, title="Run")])
    assert result.issues == [f"multiple updates target recurring task {gym.id}"]


def test_empty_recurring_update(user, make_series):
    gym = make_series()
    result = validate(user, recurring_updates=[InternalRecurringTaskUpdate(id=gym.id)])
    assert result.issues == [f"update to recurring task {gym.id} changes nothing"]


def test_deleting_a_series_frees_its_time(user, make_series):
    gym = make_series()
    assert validate(user, tasks=[task_on(tomorrow(), 18, 19)],
                    recurring_deletes=[InternalRecurringTaskDelete(recurring_task_id=gym.id)]).valid


def test_retiming_a_series_frees_the_old_time_and_blocks_the_new(user, make_series):
    gym = make_series()
    to_seven = [InternalRecurringTaskUpdate(id=gym.id, start_time=time(7), end_time=time(8))]
    assert validate(user, tasks=[task_on(tomorrow(), 18, 19)], recurring_updates=to_seven).valid
    result = validate(user, tasks=[task_on(tomorrow(), 7, 8)], recurring_updates=to_seven)
    assert result.issues == [f"new task[0] (Study) overlaps {occ(gym, tomorrow())}"]


def test_a_retimed_series_is_checked_against_existing_tasks(user, make_series, make_task, now):
    gym = make_series()
    blocker = make_task(user.user_id, hours=(utc(tomorrow(), 7) - now).total_seconds() / 3600)
    result = validate(user, recurring_updates=[InternalRecurringTaskUpdate(id=gym.id, start_time=time(7), end_time=time(8))])
    assert result.issues == [f"{occ(gym, tomorrow())} overlaps task {blocker.id}"]


def test_renaming_a_series_does_not_recheck_it(user, make_series, make_task, now):
    # A clash that already exists isn't this proposal's doing.
    gym = make_series()
    make_task(user.user_id, hours=(utc(tomorrow(), 18) - now).total_seconds() / 3600)
    assert validate(user, recurring_updates=[InternalRecurringTaskUpdate(id=gym.id, title="Weights")]).valid


def test_new_series_against_new_tasks_existing_tasks_and_each_other(user, make_task, now):
    blocker = make_task(user.user_id, hours=(utc(tomorrow() + timedelta(days=7), 19) - now).total_seconds() / 3600)
    result = validate(
        user,
        tasks=[task_on(tomorrow(), 20, 21)],
        recurring_creates=[series(title="Choir", start_time=time(19), end_time=time(21)),
                           series(title="Band", start_time=time(20, 30), end_time=time(22))],
    )
    day0, day1 = tomorrow().isoformat(), (tomorrow() + timedelta(days=7)).isoformat()
    assert f"new task[0] (Study) overlaps recurring_creates[0] (Choir) occurrence on {day0}" in result.issues
    assert f"recurring_creates[0] (Choir) occurrence on {day1} overlaps task {blocker.id}" in result.issues
    assert (f"recurring_creates[0] (Choir) occurrence on {day0} overlaps "
            f"recurring_creates[1] (Band) occurrence on {day0}") in result.issues


def test_new_series_with_room_is_valid(user, make_series):
    make_series()
    assert validate(user, tasks=[task_on(tomorrow(), 17, 18)],
                    recurring_creates=[series(title="Choir", start_time=time(19), end_time=time(21))]).valid


# --- fixed items over flexible ones: displaced, not a dead end -------------------

def test_a_fixed_series_over_a_flexible_task_lists_it_as_displaced(user, make_task, now):
    flexible = make_task(user.user_id, name="Lab report",
                         hours=(utc(tomorrow(), 19) - now).total_seconds() / 3600)

    result = validate(user, recurring_creates=[series(title="Lab", start_time=time(19), end_time=time(21),
                                                      fixed=True)])

    assert not result.valid
    assert [(d.kind, d.task_id, d.name, d.blocked_by) for d in result.displaced] == [
        ("task", flexible.id, "Lab report", "Lab")]
    [issue] = result.issues
    assert issue.endswith(f"overlaps task {flexible.id}; it is flexible, so move task {flexible.id} "
                          "out of the way instead")
    [conflict] = result.conflicts
    assert conflict.startswith("Lab overlaps Lab report on ")


def test_a_fixed_series_over_a_flexible_series_lists_each_occurrence(user, make_series):
    gym = make_series()  # flexible, weekly 18:00-19:00 from tomorrow

    result = validate(user, recurring_creates=[series(title="Lab", start_time=time(18), end_time=time(20),
                                                      fixed=True)])

    occurrences = [d for d in result.displaced if d.kind == "occurrence"]
    assert len(occurrences) >= 2
    assert {d.recurring_task_id for d in occurrences} == {gym.id}
    assert len({d.occurrence_date for d in occurrences}) == len(occurrences)


def test_a_new_flexible_task_over_a_flexible_task_displaces_nothing(user, make_task, at):
    make_task(user.user_id, hours=10, length=2)
    result = validate(user, tasks=[new(at, 11, 13)])
    assert not result.valid and result.displaced == []


def test_a_fixed_item_over_a_fixed_commitment_displaces_nothing(user, make_task, at):
    make_task(user.user_id, hours=10, fixed=True)
    result = validate(user, tasks=[new(at, 10, 11, fixed=True)])
    assert not result.valid and result.displaced == []


def test_moving_the_displaced_task_makes_the_proposal_valid(user, make_task, now):
    flexible = make_task(user.user_id, hours=(utc(tomorrow(), 19) - now).total_seconds() / 3600)
    lab = series(title="Lab", start_time=time(19), end_time=time(21), fixed=True)
    moved = InternalTaskUpdate(id=flexible.id, start_time=utc(tomorrow(), 9),
                               end_time=utc(tomorrow(), 10), fixed=False)
    assert validate(user, recurring_creates=[lab], updates=[moved]).valid


# --- nothing new in the past ---------------------------------------------------

def test_a_new_task_in_the_past_is_rejected(user, at):
    result = validate(user, tasks=[new(at, -3, -2, name="Study")])
    assert not result.valid
    [issue] = result.issues
    assert issue.startswith("new task[0] (Study) starts in the past (")
    assert result.conflicts == ["Study would be in the past"]


def test_a_new_task_starting_just_now_is_allowed(user, now):
    # The agents take a while; a proposal for "now" is a few minutes old.
    started = TaskCreate(name="Now", start_time=now - timedelta(minutes=2), end_time=now + timedelta(hours=1),
                         priority=3, fixed=False, category="work")
    assert validate(user, tasks=[started]).valid


def test_moving_a_task_into_the_past_is_rejected(user, make_task, at):
    task = make_task(user.user_id, name="Essay", hours=5)
    result = validate(user, updates=[move(task.id, at, -4, -3)])
    assert not result.valid
    assert result.issues[0].startswith(f"task {task.id} would start in the past (")
    assert result.conflicts == ["Essay would be moved into the past"]


def test_a_past_task_can_still_be_updated_without_moving_it(user, make_task):
    done = make_task(user.user_id, name="Yesterday", hours=-24)
    # Agents often resend the times unchanged alongside the real change.
    update = InternalTaskUpdate(id=done.id, start_time=done.start_time, end_time=done.end_time,
                                completed=True, fixed=False)
    assert validate(user, updates=[update]).valid


def test_moving_a_missed_task_from_the_past_to_the_future_is_allowed(user, make_task, at):
    missed = make_task(user.user_id, name="Missed", hours=-5)
    assert validate(user, updates=[move(missed.id, at, 30, 31)]).valid
