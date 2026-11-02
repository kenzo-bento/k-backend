"""metrics.metrics: weekly schedule quality on a 1-100 scale. Pure functions."""

from datetime import date, datetime, time, timedelta, timezone
from itertools import count

import pytest

from metrics.metrics import evaluate_schedule, quality_of_schedule
from model.profile import Profile
from model.task import Task

UTC = timezone.utc
MONDAY = date(2027, 1, 4)
_ids = count(1)

SCORES = ("workload_distribution", "scheduling_efficiency", "priority_alignment",
          "behavioral_realism", "preference_alignment", "overall")


def task(day: int, start: float, hours: float, priority: int = 3, fixed: bool = False,
         category: str = "work", name: str | None = None) -> Task:
    """A task on MONDAY + ``day`` starting at ``start`` o'clock UTC."""
    task_id = next(_ids)
    begin = datetime.combine(MONDAY + timedelta(days=day), time(), UTC) + timedelta(hours=start)
    return Task(id=task_id, name=name or f"Task {task_id}", start_time=begin,
                end_time=begin + timedelta(hours=hours), completed=False, priority=priority,
                fixed=fixed, category=category, updated_at=begin)


def profile(focus_time="mornings", focus_length=60, wake=time(7), sleep=time(23)) -> Profile:
    return Profile(user_id=1, wake_time=wake, sleep_time=sleep, focus_time=focus_time, focus_length=focus_length)


def scores(tasks, **kwargs):
    return evaluate_schedule(tasks, **kwargs)


def to_score(fraction: float) -> float:
    """The published 1-100 value for an internal 0-1 fraction."""
    return round(1 + 99 * fraction, 1)


# --- scale and general behaviour -----------------------------------------------

def test_empty_week_has_nothing_to_measure():
    result = scores([])
    assert all(getattr(result, name) is None for name in SCORES)
    assert quality_of_schedule([]) == 100.0


def test_all_scores_are_between_1_and_100():
    tasks = [task(0, 2, 9), task(0, 9.5, 1, priority=5), task(0, 9, 3, name="Essay #1"),
             task(0, 13, 0.25, name="Essay #2"), task(3, 21, 3, priority=1)]
    result = scores(tasks, profile=profile(), deadlines={tasks[1].id: tasks[1].start_time})
    for name in SCORES:
        value = getattr(result, name)
        assert value is not None and 1 <= value <= 100, (name, value)


def test_a_clean_week_scores_100():
    week = [task(d, 8.5, 1, priority=4 if d % 2 else 2) for d in range(5)]
    result = scores(week, profile=profile(focus_length=60))
    assert {name: getattr(result, name) for name in SCORES} == {name: 100.0 for name in SCORES}


def test_scores_map_fractions_linearly_onto_1_to_100():
    # Preference alignment for work entirely outside the focus window, at
    # exactly the preferred length, is the 0.4 length share: 1 + 99 * 0.4.
    result = scores([task(0, 21, 1)], profile=profile("mornings", focus_length=60))
    assert result.preference_alignment == to_score(0.4) == 40.6


def test_overall_is_the_mean_of_the_measured_metrics():
    result = scores([task(0, 9, 8), task(1, 9, 1)], profile=profile())
    measured = [getattr(result, n) for n in SCORES[:-1] if getattr(result, n) is not None]
    assert result.overall == pytest.approx(sum(measured) / len(measured), abs=0.1)
    assert quality_of_schedule([task(0, 9, 8), task(1, 9, 1)], profile=profile()) == result.overall


def test_week_defaults_to_the_monday_of_the_first_task():
    assert scores([task(2, 9, 1)]).week_start == MONDAY


def test_tasks_outside_the_week_are_ignored():
    result = scores([task(0, 9, 1), task(7, 9, 1), task(-1, 9, 1)], week_start=MONDAY)
    assert result.details["tasks"] == 1


def test_days_are_the_users_local_days():
    # 23:00 UTC Monday is Tuesday morning in Tokyo.
    result = scores([task(0, 23, 1)], timezone="Asia/Tokyo", week_start=MONDAY)
    assert result.details["flexible_hours_per_day"]["2027-01-05"] == 1.0
    assert result.details["flexible_hours_per_day"]["2027-01-04"] == 0.0


# --- workload distribution: overload and pile-up, not uniformity --------------

def test_front_loaded_week_is_not_penalised():
    # 6h Monday, 1h Tuesday-Friday: uneven, but nothing is overloaded.
    week = [task(0, 8.5, 3), task(0, 13, 3)] + [task(d, 9, 1) for d in range(1, 5)]
    result = scores(week)
    assert result.workload_distribution == 100.0
    assert result.details["overloaded_days"] == []


@pytest.mark.parametrize("tasks", [
    [task(d, 9, 2) for d in range(5)],   # even
    [task(2, 9, 1)],                     # one light task all week
    [task(0, 9, 2), task(4, 9, 0.5)],    # mostly empty days
])
def test_light_and_uneven_weeks_are_fine(tasks):
    assert scores(tasks).workload_distribution == 100.0


def test_overloaded_day_is_penalised():
    # 13 flexible hours on a 13.5-hour day (16h awake minus 2.5h of meals);
    # the limit is 70% of that, 9.45 hours.
    crammed = [task(0, 7.5, 0.5), task(0, 8.5, 3.5), task(0, 13, 5), task(0, 19, 4)]
    result = scores(crammed)
    assert result.details["overloaded_days"] == ["2027-01-04"]
    assert result.workload_distribution < 75


def test_overload_is_blamed_on_flexible_work_not_fixed_commitments():
    classes = [task(0, 8.5, 3.5, fixed=True), task(0, 13, 4.5, fixed=True)]
    only_fixed = scores(classes + [task(1, 9, 1)])
    flexible_on_top = scores(classes + [task(0, 19, 3), task(1, 9, 1)])

    assert only_fixed.workload_distribution == 100.0
    assert flexible_on_top.details["overloaded_days"] == ["2027-01-04"]
    assert flexible_on_top.workload_distribution < 100.0


def test_piling_most_of_the_week_onto_one_day_is_penalised():
    piled = [task(0, 8.5, 3), task(0, 13, 4.5)] + [task(d, 9, 1) for d in range(1, 3)]
    spread = [task(d, 8.5, 1.9) for d in range(5)]
    assert scores(piled).details["heaviest_day_share"] > 0.6
    assert scores(piled).workload_distribution < scores(spread).workload_distribution == 100.0


def test_only_fixed_tasks_leaves_workload_unmeasured():
    assert scores([task(0, 9, 1, fixed=True)]).workload_distribution is None


# --- scheduling efficiency: awkward gaps and needless splits -------------------

def test_15_minute_buffers_are_not_waste():
    result = scores([task(0, 9, 1), task(0, 10.25, 1), task(0, 11.5, 0.5)])
    assert result.details["wasted_minutes"] == 0
    assert result.scheduling_efficiency == 100.0


def test_30_minute_gaps_between_every_task_are_penalised():
    tight = [task(0, 8 + 1.25 * i, 1) for i in range(3)]
    gappy = [task(0, 8 + 1.5 * i, 1) for i in range(3)]
    assert scores(gappy).details["wasted_minutes"] == 30  # 2 gaps x (30 - 15)
    assert scores(gappy).scheduling_efficiency < scores(tight).scheduling_efficiency == 100.0


def test_lunch_and_long_gaps_are_not_waste():
    around_lunch = [task(0, 10.75, 1), task(0, 13, 1)]  # 75-minute gap, 60 of it lunch
    long_break = [task(0, 8, 1), task(0, 14, 1)]
    assert scores(around_lunch).details["wasted_minutes"] == 0
    assert scores(long_break).details["wasted_minutes"] == 0


def test_amount_of_work_does_not_change_efficiency():
    two_hours = [task(0, 9, 2)]
    eight_hours = [task(0, 8.5, 3.25), task(0, 13, 3), task(0, 16.25, 1.75)]
    assert scores(two_hours).scheduling_efficiency == scores(eight_hours).scheduling_efficiency == 100.0


def test_a_short_standalone_task_is_not_fragmentation():
    # 09:00-09:20, a 15-minute buffer, then 09:35.
    result = scores([task(0, 9, 1 / 3, name="Reply to email"), task(0, 9 + 35 / 60, 2, name="Essay")])
    assert result.details["needless_splits"] == 0
    assert result.scheduling_efficiency == 100.0


def test_same_day_sittings_that_fit_in_one_are_needless():
    # Two 30-minute sittings of one task on one day fit one 60-minute sitting.
    result = scores([task(0, 9, 0.5, name="Essay #1"), task(0, 14, 0.5, name="Essay #2")],
                    profile=profile(focus_length=60))
    assert result.details["needless_splits"] == 1
    assert result.scheduling_efficiency == to_score(0.5)


def test_stub_sittings_are_needless():
    result = scores([task(0, 9, 1.75, name="Essay (part 1)"), task(1, 9, 0.25, name="Essay (part 2)")])
    assert result.details["needless_splits"] == 1


def test_spreading_a_task_over_several_days_is_fine():
    sessions = [task(d, 9, 1.5, name=f"Neuroscience Study Session #{d + 1}") for d in range(3)]
    assert scores(sessions).details["needless_splits"] == 0


def test_same_day_sittings_too_long_to_merge_are_fine():
    # 2 x 90 minutes exceeds 1.5 x the 60-minute focus length.
    result = scores([task(0, 8.5, 1.5, name="Essay #1"), task(0, 14, 1.5, name="Essay #2")],
                    profile=profile(focus_length=60))
    assert result.details["needless_splits"] == 0


def test_differently_named_tasks_are_not_sittings_of_one_task():
    result = scores([task(0, 9, 0.5, name="Biology #1"), task(0, 14, 0.5, name="Chemistry #1")])
    assert result.details["needless_splits"] == 0


# --- priority alignment: enough time and lead time, not order ------------------

def test_order_within_a_day_is_not_judged():
    # Priority 3 due Tuesday before priority 5 due Friday can be right.
    urgent_first = [task(0, 9, 1, priority=5), task(0, 11, 1, priority=1)]
    urgent_last = [task(0, 9, 1, priority=1), task(0, 11, 1, priority=5)]
    assert scores(urgent_first).priority_alignment == scores(urgent_last).priority_alignment == 100.0


def test_important_tasks_need_enough_time():
    generous = [task(0, 9, 2, priority=5), task(1, 9, 1, priority=2), task(2, 9, 1, priority=2)]
    starved = [task(0, 9, 0.5, priority=5), task(1, 9, 3, priority=2), task(2, 9, 3, priority=2)]
    assert scores(generous).priority_alignment == 100.0
    assert scores(starved).priority_alignment < 50


def test_without_deadlines_or_a_priority_mix_it_is_unmeasured():
    assert scores([task(0, 9, 1, priority=3), task(1, 9, 1, priority=2)]).priority_alignment is None


def test_lower_priority_task_with_an_earlier_deadline_may_go_first():
    b = task(0, 9, 2, priority=3)   # due Tuesday
    a = task(0, 13, 2, priority=5)  # due Friday
    deadlines = {b.id: b.start_time + timedelta(days=1, hours=8),
                 a.id: a.start_time + timedelta(days=4)}
    assert scores([b, a], deadlines=deadlines).priority_alignment == 100.0


@pytest.mark.parametrize("priority, slack_hours, expected", [
    (5, 30, 1.0),     # needs 24h: plenty
    (5, 6, 0.25),     # 6 of 24 hours
    (4, 6, 0.5),      # 6 of 12 hours
    (3, 0.5, 1.0),    # lower priorities only need to finish in time
    (5, -1, 0.0),     # after the deadline
])
def test_lead_time_before_the_deadline(priority, slack_hours, expected):
    t = task(1, 9, 2, priority=priority)
    result = scores([t], deadlines={t.id: t.end_time + timedelta(hours=slack_hours)})
    assert result.priority_alignment == to_score(expected)


def test_late_tasks_are_reported_and_weighted_by_priority():
    late_important = task(1, 9, 1, priority=5)
    on_time_minor = task(2, 9, 1, priority=1)
    deadlines = {late_important.id: late_important.start_time,
                 on_time_minor.id: on_time_minor.end_time + timedelta(days=1)}
    result = scores([late_important, on_time_minor], deadlines=deadlines)
    assert result.details["finished_after_deadline"] == [late_important.id]
    # Lead time: (5*0 + 1*1) / 6; time share: equal hours for 1 of 2 high tasks.
    assert result.priority_alignment == to_score((1 / 6 + 1.0) / 2)


def test_naive_deadlines_are_read_in_the_users_timezone():
    t = task(1, 9, 1, priority=1)  # ends 10:00 UTC = 19:00 in Tokyo
    six_pm = datetime.combine(MONDAY + timedelta(days=1), time(18))  # no offset
    in_tokyo = scores([t], timezone="Asia/Tokyo", deadlines={t.id: six_pm})
    in_utc = scores([t], timezone="UTC", deadlines={t.id: six_pm})
    assert in_tokyo.details["finished_after_deadline"] == [t.id]
    assert in_utc.details["finished_after_deadline"] == []


def test_fixed_tasks_are_ignored():
    assert scores([task(0, 9, 1, priority=5, fixed=True), task(0, 11, 1, priority=1)]).priority_alignment is None


# --- behavioral realism --------------------------------------------------------

def test_8_hours_of_focused_work_in_a_day_is_unrealistic():
    # Blocks clear of meals and buffered, so only the daily load differs.
    four = [task(0, 8.5, 1.5), task(0, 10.25, 1.5), task(0, 13, 1)]
    eight = four + [task(0, 14.25, 1.5), task(0, 16, 1.5), task(0, 19, 1)]
    result = scores(eight)
    assert result.details["work_hours_per_day"]["2027-01-04"] == 8.0
    assert result.details["outside_routine"] == 0
    assert result.details["buffer_violations"] == 0
    assert result.behavioral_realism < scores(four).behavioral_realism == 100.0


def test_overlaps_are_unrealistic():
    result = scores([task(0, 9, 2), task(0, 10, 1)])
    assert result.details["overlapping_tasks"] == 2
    assert result.behavioral_realism < scores([task(0, 9, 1), task(0, 14, 1)]).behavioral_realism


def test_missing_buffers_are_counted_but_meals_count_as_a_break():
    assert scores([task(0, 9, 1), task(0, 10, 1)]).details["buffer_violations"] == 1
    assert scores([task(0, 11, 1), task(0, 13, 1)]).details["buffer_violations"] == 0
    assert scores([task(0, 9, 1, fixed=True), task(0, 10, 1, fixed=True)]).details["buffer_violations"] == 0


def test_tasks_during_sleep_or_meals_are_unrealistic():
    result = scores([task(0, 2, 1), task(0, 12, 1), task(0, 18.5, 1), task(0, 9, 1)])
    assert result.details["outside_routine"] == 3


def test_breakfast_follows_the_wake_time():
    late_riser = profile(wake=time(9))
    # Breakfast is 10:00-10:30 for this user.
    assert scores([task(0, 10, 1)], profile=late_riser).details["outside_routine"] == 1
    assert scores([task(0, 8, 1)], profile=late_riser).details["outside_routine"] == 1
    assert scores([task(0, 10.5, 1)], profile=late_riser).details["outside_routine"] == 0


def test_late_sleepers_can_work_after_midnight():
    night_owl = profile(focus_time="evenings", wake=time(10), sleep=time(2))
    assert scores([task(1, 0.5, 1)], profile=night_owl).details["outside_routine"] == 0


def test_sessions_much_longer_than_the_focus_length_are_unrealistic():
    short_focus = profile(focus_length=45)
    assert scores([task(0, 8.5, 3)], profile=short_focus).behavioral_realism < \
        scores([task(0, 8.5, 1)], profile=short_focus).behavioral_realism


# --- preference alignment ------------------------------------------------------

def test_no_profile_means_no_preference_score():
    assert scores([task(0, 9, 1)]).preference_alignment is None


def test_late_night_study_despite_morning_preference_is_penalised():
    mornings = profile("mornings", focus_length=60)
    assert scores([task(d, 8.5, 1) for d in range(3)], profile=mornings).preference_alignment == 100.0
    night = scores([task(d, 21, 1) for d in range(3)], profile=mornings)
    assert night.preference_alignment == to_score(0.4)
    assert night.details["focus_window_share"] == 0.0


@pytest.mark.parametrize("focus_time, start", [("afternoons", 14), ("evenings", 19.5)])
def test_each_focus_window(focus_time, start):
    assert scores([task(0, start, 1)], profile=profile(focus_time)).preference_alignment == 100.0


def test_session_length_closeness():
    # In the window (0.6) plus half the preferred length's fit (0.4 * 0.5).
    assert scores([task(0, 8.5, 2)], profile=profile(focus_length=60)).preference_alignment == to_score(0.8)


def test_personal_tasks_and_fixed_work_do_not_count_for_preferences():
    tasks = [task(0, 21, 1, category="personal"), task(1, 21, 1, fixed=True)]
    assert scores(tasks, profile=profile()).preference_alignment is None
