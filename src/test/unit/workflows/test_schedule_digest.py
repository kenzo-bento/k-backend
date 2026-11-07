"""workflows.schedule_digest: the schedule as prompt lines."""

from datetime import datetime, timezone

from workflows.schedule_digest import upcoming


def test_upcoming_lists_seven_days_with_their_items(user, make_task):
    task = make_task(user.user_id, name="Essay", hours=26)
    make_task(user.user_id, name="Next month", hours=24 * 30)

    digest = upcoming(user.user_id, "UTC", 7)

    day_lines = [line for line in digest.splitlines() if not line.startswith(" ")]
    assert len(day_lines) == 7
    assert day_lines[0] == f"{datetime.now(timezone.utc):%a %Y-%m-%d}"
    assert f'task {task.id} "Essay" (flexible, work, priority 3)' in digest
    assert "Next month" not in digest


def test_inventory_lists_series_and_one_off_tasks_with_their_ids(user, make_task, conn):
    from datetime import date, time
    import service.recurring as recurring_service
    from model.task import RecurringTaskCreate
    from workflows.schedule_digest import inventory

    gym = make_task(user.user_id, name="Gym", hours=30)
    with conn:
        [choir] = recurring_service.create(conn, user.user_id, [RecurringTaskCreate(
            title="Choir", day_of_week=1, start_time=time(19), end_time=time(21), fixed=True,
            start_date=date.today(), category="personal", timezone="UTC")])

    text, known = inventory(user.user_id, "UTC")

    assert f'series {choir.id} "Choir" every Tuesday 19:00-21:00 (fixed, personal)' in text
    assert f'task {gym.id} "Gym"' in text
    assert known == {"task": {gym.id}, "series": {choir.id}, "all_day": set()}


def test_all_day_items_are_listed_first_on_every_day_they_cover_and_in_the_inventory(conn, user):
    import data.all_day as all_day_data
    from model.all_day import AllDayTaskCreate
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    import workflows.schedule_digest as digest

    today = _dt.now(_tz.utc).date()
    with conn:
        [trip] = all_day_data.create(conn, [AllDayTaskCreate(
            name="Boston", start_date=today + _td(days=1), end_date=today + _td(days=2),
            category="personal", fixed=True)], user.user_id)

    text = digest.upcoming(user.user_id, "UTC", 4)
    lines = text.splitlines()
    covered = [i for i, line in enumerate(lines) if f'all_day {trip.id} "Boston"' in line]
    assert len(covered) == 2
    assert all(lines[i - 1][0] != " " for i in covered)  # first under its day heading

    listed, known = digest.inventory(user.user_id, "UTC")
    assert f'all_day {trip.id} "Boston"' in listed
    assert known["all_day"] == {trip.id}
