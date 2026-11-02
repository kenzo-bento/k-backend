"""tools.schedule_tools: the deterministic tools the scheduler and reviewer call."""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import tools.schedule_tools as tools

UTC = timezone.utc


def runtime(user, tz="UTC"):
    return SimpleNamespace(context={"user_id": str(user.user_id), "timezone": tz})


def iso(value: datetime) -> str:
    return value.isoformat()


def task_dict(start, end, name="New", priority=3, fixed=False):
    return {"name": name, "start_time": iso(start), "end_time": iso(end),
            "priority": priority, "fixed": fixed, "category": "work"}


def validate(user, tz="UTC", **kwargs):
    return tools.validate_schedule.func(runtime(user, tz), **kwargs)


def score(user, **kwargs):
    return tools.score_schedule.func(runtime(user), **kwargs)


# --- helpers -------------------------------------------------------------------

def test_free_gaps():
    t = lambda h: datetime(2027, 1, 1, h, tzinfo=UTC)
    busy = [(t(10), t(11)), (t(10), t(12)), (t(15), t(16))]

    gaps = tools._free_gaps(busy, t(8), t(18), timedelta(minutes=60))

    assert gaps == [(t(8), t(10)), (t(12), t(15)), (t(16), t(18))]


def test_free_gaps_drops_short_gaps():
    t = lambda h, m=0: datetime(2027, 1, 1, h, m, tzinfo=UTC)
    gaps = tools._free_gaps([(t(9), t(9, 45))], t(9), t(10), timedelta(minutes=30))
    assert gaps == []


def test_local_hour_handles_midnight_and_timezones():
    tz = ZoneInfo("Asia/Tokyo")
    assert tools._local_hour(date(2027, 1, 1), 9, tz) == datetime(2027, 1, 1, 0, tzinfo=UTC)
    assert tools._local_hour(date(2027, 1, 1), 24, tz) == datetime(2027, 1, 1, 15, tzinfo=UTC)


@pytest.mark.parametrize("priority, ok", [(1, True), (5, True), (None, True), (0, False), (6, False)])
def test_priority_issue(priority, ok):
    assert (tools._priority_issue("x", priority) is None) is ok


def test_timezone_is_required():
    with pytest.raises(ValueError):
        tools._timezone(SimpleNamespace(context={"user_id": "1"}))
    with pytest.raises(ValueError):
        tools._timezone(SimpleNamespace(context={"user_id": "1", "timezone": "Mars/Base"}))


# --- validate_schedule ---------------------------------------------------------

def test_validate_accepts_a_clean_proposal(user, make_task, now):
    make_task(user.user_id, hours=10)
    result = validate(user, tasks=[task_dict(now + timedelta(hours=12), now + timedelta(hours=13))])
    assert result["valid"], result["issues"]
    assert result["checked"] == {"new_tasks": 1, "updates": 0, "existing_tasks": 1}


def test_validate_reports_overlaps(user, make_task, now):
    fixed = make_task(user.user_id, hours=10, fixed=True)
    result = validate(user, tasks=[task_dict(now + timedelta(hours=10), now + timedelta(hours=11))])
    assert result["issues"] == [f"new task[0] (New) overlaps fixed commitment task {fixed.id}"]


def test_validate_reports_unparseable_tasks_and_bad_priority(user, now):
    result = validate(user, tasks=[
        {"name": "missing times"},
        task_dict(now + timedelta(hours=1), now + timedelta(hours=2), priority=9),
    ])
    assert not result["valid"]
    assert any(i.startswith("new task[0] is invalid") for i in result["issues"])
    assert any("priority 9" in i for i in result["issues"])


def test_validate_rejects_tasks_outside_the_planning_window(user, now):
    result = validate(user, days=7, tasks=[task_dict(now + timedelta(days=9), now + timedelta(days=9, hours=1))])
    assert any("planning window" in i for i in result["issues"])


def test_validate_warns_about_the_past(user, now):
    result = validate(user, tasks=[task_dict(now - timedelta(hours=3), now - timedelta(hours=2))])
    assert result["valid"]
    assert any("past" in w for w in result["warnings"])


def test_validate_rejects_moving_a_fixed_task(user, make_task, now):
    fixed = make_task(user.user_id, hours=10, fixed=True)
    result = validate(user, updates=[{"id": fixed.id, "fixed": True,
                                      "start_time": iso(now + timedelta(hours=20)),
                                      "end_time": iso(now + timedelta(hours=21))}])
    assert not result["valid"]


def test_validate_reads_offset_less_times_in_the_context_timezone(user, conn):
    import data.task as task_data
    from model.task import TaskCreate
    day = datetime.now(UTC).date() + timedelta(days=2)
    utc_start = datetime.combine(day, datetime.min.time(), UTC).replace(hour=15)
    with conn:
        task_data.create(conn, [TaskCreate(name="Call", start_time=utc_start, end_time=utc_start + timedelta(hours=1),
                                           priority=3, fixed=True, category="work")], user.user_id)
    local = datetime.combine(day, datetime.min.time()).replace(hour=10)  # 10:00 EST == 15:00 UTC
    proposal = {"tasks": [{"name": "Clash", "start_time": local.isoformat(),
                           "end_time": (local + timedelta(hours=1)).isoformat(),
                           "priority": 3, "fixed": False, "category": "work"}]}

    assert not validate(user, "America/New_York", **proposal)["valid"]
    assert validate(user, "UTC", **proposal)["valid"]


# --- score_schedule ------------------------------------------------------------

def test_score_is_100_for_a_single_task(user, now):
    result = score(user, tasks=[task_dict(now + timedelta(hours=10), now + timedelta(hours=11))])
    assert result["score"] == 100


def test_score_penalises_overlaps(user, make_task, now):
    make_task(user.user_id, hours=10, fixed=True)
    result = score(user, tasks=[task_dict(now + timedelta(hours=10), now + timedelta(hours=11))])
    assert result["breakdown"]["overlaps"] == -40


def test_score_penalises_short_sessions(user, now):
    result = score(user, tasks=[task_dict(now + timedelta(hours=10), now + timedelta(hours=10, minutes=15))])
    assert result["breakdown"]["fragmentation"] == -5


def test_infeasible_proposal_scores_zero(user):
    result = score(user, updates=[{"id": 999, "fixed": False}])
    assert result["score"] == 0


# --- get_available_slots ---------------------------------------------------------

def test_available_slots_exclude_busy_time(user, make_task, now):
    # Noon two days ahead, not "now + N hours": slots are cut at midnight
    # and gaps under min_minutes are dropped, so a task landing just after
    # midnight leaves no slot ending at its start.
    noon = datetime.combine(now.date() + timedelta(days=2), datetime.min.time(), UTC).replace(hour=12)
    busy = make_task(user.user_id, hours=(noon - now).total_seconds() / 3600, length=2)
    result = tools.get_available_slots.func(runtime(user), days=3, min_minutes=30,
                                            day_start_hour=0, day_end_hour=24)

    assert result["busy_tasks"] == 1
    for slot in result["slots"]:
        start, end = datetime.fromisoformat(slot["start"]), datetime.fromisoformat(slot["end"])
        assert slot["minutes"] >= 30
        assert end <= busy.start_time or start >= busy.end_time
    # The busy period is a gap between two free slots.
    assert any(datetime.fromisoformat(s["end"]) == busy.start_time for s in result["slots"])
    assert any(datetime.fromisoformat(s["start"]) == busy.end_time for s in result["slots"])


def test_gaps_shorter_than_min_minutes_are_dropped(user, make_task, now):
    # A task starting 10 minutes after midnight leaves a 10-minute gap.
    midnight = datetime.combine(now.date() + timedelta(days=2), datetime.min.time(), UTC)
    busy = make_task(user.user_id, hours=(midnight - now).total_seconds() / 3600 + 1 / 6, length=1)
    result = tools.get_available_slots.func(runtime(user), days=3, min_minutes=30,
                                            day_start_hour=0, day_end_hour=24)
    starts = [datetime.fromisoformat(s["start"]) for s in result["slots"]]
    assert midnight not in starts
    assert busy.end_time in starts


def test_available_slots_validate_arguments(user):
    with pytest.raises(ValueError):
        tools.get_available_slots.func(runtime(user), days=0)
    with pytest.raises(ValueError):
        tools.get_available_slots.func(runtime(user), day_start_hour=20, day_end_hour=8)
