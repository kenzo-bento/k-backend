"""tools.task_tools: task lookups and get_quality_of_schedule."""

from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import data.profile as profile_data
import data.task as task_data
import tools.task_tools as task_tools
from model.profile import ProfileCreate
from model.task import InternalTaskUpdate, TaskCreate, TaskUpdate
from schemas.schedule import ScheduleProposal

UTC = timezone.utc
TZ = "America/New_York"


def runtime(user, tz=TZ):
    return SimpleNamespace(context={"user_id": str(user.user_id), "timezone": tz})


@pytest.fixture
def local():
    """Offset-less wall-clock time in TZ, ``day`` days from tomorrow."""
    tomorrow = datetime.now(ZoneInfo(TZ)).date() + timedelta(days=1)
    return lambda day, hour: datetime.combine(tomorrow + timedelta(days=day), time()) + timedelta(hours=hour)


def new(local, day, hour, length=1, name="New", priority=3, fixed=False, category="work"):
    return TaskCreate(name=name, start_time=local(day, hour), end_time=local(day, hour + length),
                      priority=priority, fixed=fixed, category=category)


def score(user, proposal=None):
    return task_tools.get_quality_of_schedule.func(runtime(user), proposal or ScheduleProposal())


# --- lookups ---------------------------------------------------------------------

def test_task_history_and_week_lookups(user, make_task):
    past = make_task(user.user_id, "Past", hours=-48)
    ahead = make_task(user.user_id, "Ahead", hours=48)
    far = make_task(user.user_id, "Far", hours=24 * 20)

    assert {t.id for t in task_tools.get_task_history.func(runtime(user))} == {past.id, ahead.id, far.id}
    assert [t.id for t in task_tools.get_next_week_tasks.func(runtime(user))] == [ahead.id]
    assert [t.id for t in task_tools.get_past_week_tasks.func(runtime(user))] == [past.id]


# --- get_quality_of_schedule -----------------------------------------------------

def test_returns_a_score_and_every_metric(user):
    result = score(user)
    assert result["score"] == 100.0  # nothing to judge
    for key in ("workload_distribution", "scheduling_efficiency", "priority_alignment",
                "behavioral_realism", "preference_alignment", "details", "week_start"):
        assert key in result
    assert "overall" not in result


def test_scores_the_seven_days_starting_today_in_the_users_timezone(user):
    assert score(user)["week_start"] == datetime.now(ZoneInfo(TZ)).date().isoformat()


def test_new_tasks_are_scored_in_the_users_local_time(user, local):
    # 02:00 New York time is asleep; 02:00 UTC would be 21:00 the evening before.
    result = score(user, ScheduleProposal(tasks=[new(local, 1, 2)]))
    assert result["details"]["outside_routine"] == 1


def test_a_bad_proposal_scores_lower_than_a_good_one(user, local):
    good = ScheduleProposal(tasks=[new(local, 0, 8.5), new(local, 1, 8.5)])
    bad = ScheduleProposal(tasks=[new(local, 0, 9, length=2), new(local, 0, 10), new(local, 1, 2, length=4)])
    good_score, bad_score = score(user, good)["score"], score(user, bad)["score"]
    assert good_score == 100.0
    assert bad_score < good_score
    assert score(user, bad)["details"]["overlapping_tasks"] == 2


def test_updates_are_applied_in_memory_only(conn, user, make_task, local):
    stored = make_task(user.user_id, "Laundry", hours=30)
    proposal = ScheduleProposal(updates=[InternalTaskUpdate(
        id=stored.id, start_time=local(2, 2), end_time=local(2, 3), fixed=False)])

    result = score(user, proposal)

    assert result["details"]["outside_routine"] == 1  # moved to 2 a.m.
    assert task_data.get_one(conn, stored.id, user.user_id).start_time == stored.start_time


def test_apply_proposal(user, make_task):
    stored = make_task(user.user_id, "Laundry")
    tz = ZoneInfo(TZ)
    local_start = datetime(2027, 3, 1, 9, 0)
    proposal = ScheduleProposal(
        tasks=[TaskCreate(name="A", start_time=local_start, end_time=local_start + timedelta(hours=1),
                          priority=3, fixed=False, category="work"),
               TaskCreate(name="B", start_time=local_start, end_time=local_start + timedelta(hours=2),
                          priority=3, fixed=False, category="work")],
        updates=[InternalTaskUpdate(id=stored.id, name="Laundry (moved)", start_time=local_start,
                                    end_time=local_start + timedelta(hours=1), fixed=True),
                 InternalTaskUpdate(id=999, name="unknown", fixed=False)],
    )

    tasks = {t.id: t for t in task_tools._apply_proposal([stored], proposal, tz)}

    assert set(tasks) == {stored.id, -1, -2}
    moved = tasks[stored.id]
    assert (moved.name, moved.fixed) == ("Laundry (moved)", True)
    assert moved.start_time == local_start.replace(tzinfo=tz).astimezone(UTC)
    assert tasks[-1].name == "A"


def test_an_update_that_ends_before_it_starts_is_skipped(user, make_task):
    stored = make_task(user.user_id)
    bad = InternalTaskUpdate(id=stored.id, end_time=stored.start_time - timedelta(hours=1), fixed=False)
    [kept] = task_tools._apply_proposal([stored], ScheduleProposal(updates=[bad]), ZoneInfo(TZ))
    assert kept == stored


def test_completed_tasks_are_not_scored(conn, user, make_task):
    done = make_task(user.user_id, hours=24)
    with conn:
        task_data.modify(conn, done.id, TaskUpdate(completed=True, fixed=False), user.user_id)
    assert score(user)["details"]["tasks"] == 0


def test_uses_the_stored_profile(conn, user, local):
    with conn:
        profile_data.create(ProfileCreate(wake_time=time(7), sleep_time=time(23), focus_time="evenings",
                                          focus_length=60), conn, user.user_id)
    morning = score(user, ScheduleProposal(tasks=[new(local, 0, 9)]))
    evening = score(user, ScheduleProposal(tasks=[new(local, 0, 19.5)]))
    assert evening["preference_alignment"] == 100.0
    assert morning["preference_alignment"] < evening["preference_alignment"]


def test_without_a_profile_preferences_are_unmeasured(user, local):
    assert score(user, ScheduleProposal(tasks=[new(local, 0, 9)]))["preference_alignment"] is None


# --- windows and trimmed fields -----------------------------------------------

def test_future_tasks_default_to_four_weeks_and_trim_fields(user, make_task):
    soon = make_task(user.user_id, "Soon", hours=24)
    make_task(user.user_id, "Later", hours=24 * 40)

    items = task_tools.get_all_future_tasks.func(runtime(user))

    assert [item.name for item in items] == ["Soon"]
    assert items[0].id == soon.id
    assert "source" not in items[0].model_dump() and "project_id" not in items[0].model_dump()


def test_future_tasks_take_a_window_and_clamp_it(user, make_task, local):
    make_task(user.user_id, "Later", hours=24 * 40)
    start = local(0, 0).date()
    found = task_tools.get_all_future_tasks.func(runtime(user), start, start + timedelta(days=60))
    assert [item.name for item in found] == ["Later"]

    clamped = task_tools.get_all_future_tasks.func(runtime(user), start, start + timedelta(days=400))
    assert [item.name for item in clamped] == ["Later"]  # within the first eight weeks
    far = task_tools.get_all_future_tasks.func(runtime(user), start + timedelta(days=60), start + timedelta(days=400))
    assert far == []


def test_history_defaults_to_eight_weeks_back(user, make_task):
    make_task(user.user_id, "Recent", hours=-24 * 10)
    make_task(user.user_id, "Ancient", hours=-24 * 90)
    assert [item.name for item in task_tools.get_task_history.func(runtime(user))] == ["Recent"]
