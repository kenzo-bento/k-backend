"""service.recurring: rules plus exceptions, expanded on read."""

from datetime import date, datetime, time, timedelta, timezone

import pytest

import data.exceptions as exceptions_data
import data.recurring as recurring_data
import data.recurring_google as recurring_google
import data.task as task_data
import service.recurring as recurring
from error import Missing
from model.task import RecurringException, RecurringTask, RecurringTaskCreate, RecurringTaskUpdate, TaskUpdate

UTC = timezone.utc


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=UTC)


def rule(**fields) -> RecurringTask:
    values = dict(id=1, title="Gym", day_of_week=0, start_time=time(18), end_time=time(19), fixed=False,
                  start_date=date(2027, 1, 4), category="personal", timezone="UTC")
    values.update(fields)
    return RecurringTask(**values)


def exception(day, kind, start=None, end=None, rule_id=1):
    return RecurringException(recurring_task_id=rule_id, occurrence_date=day, kind=kind,
                              new_start_time=start, new_end_time=end)


def expand(rules, exceptions, start, end):
    return recurring.expand_rules(rules, exceptions, start, end)


# --- pure expansion ------------------------------------------------------------

def test_expands_weekly_across_month_boundaries():
    # 2027-01-04 is a Monday.
    items = expand([rule()], [], at(date(2027, 1, 25), 0), at(date(2027, 3, 2), 0))
    assert [o.occurrence_date for o in items] == [
        date(2027, 1, 25), date(2027, 2, 1), date(2027, 2, 8), date(2027, 2, 15),
        date(2027, 2, 22), date(2027, 3, 1),
    ]
    assert all((o.start_time.time(), o.end_time.time()) == (time(18), time(19)) for o in items)
    assert all(o.recurring_task_id == 1 and not o.is_exception and not o.moved for o in items)


def test_respects_start_and_end_dates():
    weekly = rule(start_date=date(2027, 1, 11), end_date=date(2027, 1, 25))
    items = expand([weekly], [], at(date(2027, 1, 1), 0), at(date(2027, 3, 1), 0))
    assert [o.occurrence_date for o in items] == [date(2027, 1, 11), date(2027, 1, 18), date(2027, 1, 25)]


def test_occurrences_keep_their_local_time_across_daylight_saving():
    # The UK moves to BST on 2027-03-28; the US leaves DST on 2027-11-07.
    london = expand([rule(timezone="Europe/London")], [], at(date(2027, 3, 20), 0), at(date(2027, 4, 1), 0))
    assert [o.start_time for o in london] == [at(date(2027, 3, 22), 18), at(date(2027, 3, 29), 17)]

    new_york = rule(start_time=time(9), end_time=time(10), timezone="America/New_York")
    items = expand([new_york], [], at(date(2027, 10, 30), 0), at(date(2027, 11, 10), 0))
    assert [o.start_time for o in items] == [at(date(2027, 11, 1), 13), at(date(2027, 11, 8), 14)]


def test_an_end_before_the_start_runs_past_midnight():
    [item] = expand([rule(start_time=time(23), end_time=time(1))], [], at(date(2027, 1, 4), 0), at(date(2027, 1, 6), 0))
    assert (item.start_time, item.end_time) == (at(date(2027, 1, 4), 23), at(date(2027, 1, 5), 1))


def test_range_edges_are_exclusive():
    # 18:00-19:00 on the 4th: a range ending at 18:00 or starting at 19:00 misses it.
    assert expand([rule()], [], at(date(2027, 1, 4), 0), at(date(2027, 1, 4), 18)) == []
    assert expand([rule()], [], at(date(2027, 1, 4), 19), at(date(2027, 1, 5), 0)) == []


def test_exceptions_are_applied():
    exceptions = [
        exception(date(2027, 1, 4), "cancelled"),
        exception(date(2027, 1, 11), "moved", at(date(2027, 1, 12), 7), at(date(2027, 1, 12), 8)),
        exception(date(2027, 1, 18), "completed"),
        exception(date(2027, 1, 25), "completed", at(date(2027, 1, 25), 6), at(date(2027, 1, 25), 7)),
    ]
    items = {o.occurrence_date: o for o in expand([rule()], exceptions, at(date(2027, 1, 1), 0), at(date(2027, 2, 1), 0))}

    assert date(2027, 1, 4) not in items
    moved = items[date(2027, 1, 11)]
    assert (moved.start_time, moved.moved, moved.is_exception, moved.completed) == (at(date(2027, 1, 12), 7), True, True, False)
    assert (items[date(2027, 1, 18)].completed, items[date(2027, 1, 18)].moved) == (True, False)
    assert (items[date(2027, 1, 25)].completed, items[date(2027, 1, 25)].start_time) == (True, at(date(2027, 1, 25), 6))


def test_moved_occurrences_follow_their_new_time_across_the_range():
    moved_out = exception(date(2027, 1, 4), "moved", at(date(2027, 2, 2), 7), at(date(2027, 2, 2), 8))
    january = expand([rule()], [moved_out], at(date(2027, 1, 1), 0), at(date(2027, 1, 8), 0))
    assert january == []

    february = expand([rule()], [moved_out], at(date(2027, 2, 1), 0), at(date(2027, 2, 3), 0))
    assert [(o.occurrence_date, o.start_time) for o in february] == [
        (date(2027, 2, 1), at(date(2027, 2, 1), 18)),
        (date(2027, 1, 4), at(date(2027, 2, 2), 7)),
    ]


def test_an_exception_on_a_date_the_rule_does_not_have_is_ignored():
    stray = exception(date(2027, 1, 5), "moved", at(date(2027, 1, 6), 7), at(date(2027, 1, 6), 8))
    items = expand([rule()], [stray], at(date(2027, 1, 1), 0), at(date(2027, 1, 8), 0))
    assert [o.occurrence_date for o in items] == [date(2027, 1, 4)]


# --- with the database ---------------------------------------------------------

def today() -> date:
    return datetime.now(UTC).date()


def new_rule(**fields) -> RecurringTaskCreate:
    """Weekly, 18:00-19:00 UTC, first occurrence tomorrow."""
    tomorrow = today() + timedelta(days=1)
    values = dict(title="Gym", day_of_week=tomorrow.weekday(), start_time=time(18), end_time=time(19),
                  fixed=False, start_date=tomorrow, category="personal", timezone="UTC")
    values.update(fields)
    return RecurringTaskCreate(**values)


@pytest.fixture
def make_rule(conn, user):
    def make(**fields):
        with conn:
            [created] = recurring.create(conn, user.user_id, [new_rule(**fields)])
        return created
    return make


def nth(n: int) -> date:
    """The date of the rule's n-th occurrence from tomorrow (0-based)."""
    return today() + timedelta(days=1 + 7 * n)


def upcoming(conn, user, weeks=10):
    now = datetime.now(UTC)
    return recurring.expand(conn, user.user_id, now - timedelta(days=60), now + timedelta(weeks=weeks))


def test_nothing_is_stored_for_occurrences(conn, user, make_rule):
    make_rule()
    assert task_data.get_all(conn, user.user_id) == []
    assert [o.occurrence_date for o in upcoming(conn, user, weeks=10)][:3] == [nth(0), nth(1), nth(2)]


def test_any_range_can_be_expanded(conn, user, make_rule):
    created = make_rule()
    start = at(nth(52), 0)
    [item] = recurring.expand(conn, user.user_id, start, start + timedelta(days=1))
    assert (item.recurring_task_id, item.occurrence_date) == (created.id, nth(52))


def test_expansion_is_scoped_to_the_user(conn, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    with conn:
        recurring.create(conn, alice.user_id, [new_rule()])
    now = datetime.now(UTC)
    assert recurring.expand(conn, bob.user_id, now, now + timedelta(weeks=4)) == []


def test_move_and_move_back(conn, user, make_rule):
    created = make_rule()
    with conn:
        recurring.apply_move(conn, user.user_id, created.id, nth(1), at(nth(1), 7), at(nth(1), 8))
    moved = [o for o in upcoming(conn, user) if o.occurrence_date == nth(1)][0]
    assert (moved.start_time, moved.moved) == (at(nth(1), 7), True)

    with conn:
        assert recurring.apply_move(conn, user.user_id, created.id, nth(1), at(nth(1), 18), at(nth(1), 19)) is None
    assert exceptions_data.get_for_rule(conn, user.user_id, created.id) == []


def test_cancel_and_restore(conn, user, make_rule):
    created = make_rule()
    with conn:
        recurring.apply_cancel(conn, user.user_id, created.id, nth(0))
    assert nth(0) not in [o.occurrence_date for o in upcoming(conn, user)]

    with conn:
        recurring.apply_restore(conn, user.user_id, created.id, nth(0))
    assert nth(0) in [o.occurrence_date for o in upcoming(conn, user)]


def test_complete_keeps_a_moved_time(conn, user, make_rule):
    created = make_rule()
    with conn:
        recurring.apply_move(conn, user.user_id, created.id, nth(0), at(nth(0), 7), at(nth(0), 8))
        recurring.apply_complete(conn, user.user_id, created.id, nth(0))
    item = [o for o in upcoming(conn, user) if o.occurrence_date == nth(0)][0]
    assert (item.completed, item.start_time) == (True, at(nth(0), 7))

    with conn:
        recurring.apply_complete(conn, user.user_id, created.id, nth(0), completed=False)
    item = [o for o in upcoming(conn, user) if o.occurrence_date == nth(0)][0]
    assert (item.completed, item.start_time) == (False, at(nth(0), 7))


def test_a_cancelled_occurrence_cannot_be_completed(conn, user, make_rule):
    created = make_rule()
    with conn:
        recurring.apply_cancel(conn, user.user_id, created.id, nth(0))
    with pytest.raises(ValueError):
        recurring.apply_complete(conn, user.user_id, created.id, nth(0))


def test_occurrence_changes_need_a_real_occurrence_of_the_users_rule(conn, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    with conn:
        [created] = recurring.create(conn, alice.user_id, [new_rule()])
    with pytest.raises(Missing):
        recurring.apply_cancel(conn, alice.user_id, created.id, nth(0) + timedelta(days=1))
    with pytest.raises(Missing):
        recurring.apply_cancel(conn, bob.user_id, created.id, nth(0))


def test_detach_makes_a_one_off_task_and_cancels_the_date(conn, user, make_rule):
    created = make_rule()
    with conn:
        task = recurring.apply_detach(conn, user.user_id, created.id, nth(0),
                                      TaskUpdate(name="Gym with Sam", priority=5, fixed=False))
    assert (task.name, task.priority, task.start_time) == ("Gym with Sam", 5, at(nth(0), 18))
    assert task_data.get_all(conn, user.user_id) == [task]
    assert nth(0) not in [o.occurrence_date for o in upcoming(conn, user)]


# --- editing and deleting the series --------------------------------------------

def test_a_title_change_is_made_in_place(conn, user, make_rule):
    created = make_rule(start_date=today() - timedelta(days=13))
    with conn:
        change = recurring.apply_modify(conn, created.id, RecurringTaskUpdate(title="Weights"), user.user_id)
    assert (change.rule.id, change.ended) == (created.id, None)
    assert {o.name for o in upcoming(conn, user)} == {"Weights"}


def test_a_timing_change_splits_a_started_series(conn, user, make_rule):
    created = make_rule(start_date=today() - timedelta(days=13))
    last_week = [o for o in upcoming(conn, user) if o.occurrence_date < today()]
    assert last_week

    with conn:
        change = recurring.apply_modify(conn, created.id,
                                        RecurringTaskUpdate(start_time=time(7), end_time=time(8)), user.user_id)

    assert change.rule.id != created.id and change.rule.start_date == today()
    assert change.ended.end_date == today() - timedelta(days=1)
    items = upcoming(conn, user)
    past = [o for o in items if o.occurrence_date < today()]
    future = [o for o in items if o.occurrence_date >= today()]
    # The past keeps the times it had; from today the series is at 7:00.
    assert [(o.occurrence_date, o.start_time.time()) for o in past] == [(o.occurrence_date, time(18)) for o in last_week]
    assert future and all(o.start_time.time() == time(7) and o.recurring_task_id == change.rule.id for o in future)


def test_a_split_keeps_future_exceptions_whose_date_still_occurs(conn, user, make_rule):
    created = make_rule(start_date=today() - timedelta(days=13))
    with conn:
        recurring.apply_cancel(conn, user.user_id, created.id, nth(1))
        change = recurring.apply_modify(conn, created.id,
                                        RecurringTaskUpdate(start_time=time(7), end_time=time(8)), user.user_id)

    assert [e.occurrence_date for e in exceptions_data.get_for_rule(conn, user.user_id, change.rule.id)] == [nth(1)]
    assert nth(1) not in [o.occurrence_date for o in upcoming(conn, user)]


def test_a_split_drops_future_exceptions_whose_date_no_longer_occurs(conn, user, make_rule):
    created = make_rule(start_date=today() - timedelta(days=13))
    past_day = [o.occurrence_date for o in upcoming(conn, user) if o.occurrence_date < today()][0]
    with conn:
        recurring.apply_complete(conn, user.user_id, created.id, past_day)
        recurring.apply_cancel(conn, user.user_id, created.id, nth(1))
        change = recurring.apply_modify(conn, created.id,
                                        RecurringTaskUpdate(day_of_week=(nth(0).weekday() + 2) % 7), user.user_id)

    assert exceptions_data.get_for_rule(conn, user.user_id, change.rule.id) == []
    # The past exception stays with the old rule.
    assert [e.occurrence_date for e in exceptions_data.get_for_rule(conn, user.user_id, created.id)] == [past_day]


def test_a_series_that_has_not_started_changes_in_place(conn, user, make_rule):
    created = make_rule()
    with conn:
        recurring.apply_cancel(conn, user.user_id, created.id, nth(1))
        change = recurring.apply_modify(conn, created.id,
                                        RecurringTaskUpdate(day_of_week=(nth(0).weekday() + 1) % 7), user.user_id)
    assert (change.rule.id, change.ended) == (created.id, None)
    # Its exception no longer falls on one of its dates.
    assert exceptions_data.get_for_rule(conn, user.user_id, created.id) == []


def test_delete_ends_a_started_series_yesterday(conn, user, make_rule):
    created = make_rule(start_date=today() - timedelta(days=13))
    with conn:
        recurring.apply_cancel(conn, user.user_id, created.id, nth(1))
        recurring.apply_delete(conn, created.id, user.user_id)

    assert recurring_data.get_one(conn, created.id, user.user_id).end_date == today() - timedelta(days=1)
    items = upcoming(conn, user)
    assert items and all(o.occurrence_date < today() for o in items)
    assert exceptions_data.get_for_rule(conn, user.user_id, created.id) == []


def test_delete_removes_a_series_that_has_not_started(conn, user, make_rule):
    created = make_rule()
    with conn:
        recurring.apply_cancel(conn, user.user_id, created.id, nth(1))
        recurring.apply_delete(conn, created.id, user.user_id)
    with pytest.raises(Missing):
        recurring_data.get_one(conn, created.id, user.user_id)
    assert upcoming(conn, user) == []


# --- Google ------------------------------------------------------------------------

@pytest.fixture
def connected(user, connect_google, fake_google):
    connect_google(user.user_id)
    return fake_google


def series_event(conn, user, fake, rule_id):
    return fake.store[recurring_google.get_event_id(conn, user.user_id, rule_id)]


def test_a_series_is_one_recurring_google_event(conn, user, connected, make_rule):
    import service.integration as integration
    created = make_rule(timezone="Europe/London")
    integration.push_series(conn, user.user_id, created.id)

    [(_, event_id, body)] = connected.called("insert")
    assert body["recurrence"] == [f"RRULE:FREQ=WEEKLY;BYDAY={integration.WEEKDAYS[created.day_of_week]}"]
    assert body["start"] == {"dateTime": f"{nth(0).isoformat()}T18:00:00", "timeZone": "Europe/London"}
    assert body["extendedProperties"]["private"]["k_recurring_id"] == str(created.id)
    assert recurring_google.get_event_id(conn, user.user_id, created.id) == event_id


def test_an_end_date_becomes_until(conn, user, connected, make_rule):
    import service.integration as integration
    created = make_rule(end_date=nth(2))
    integration.push_series(conn, user.user_id, created.id)
    assert series_event(conn, user, connected, created.id)["recurrence"][0].endswith(
        f";UNTIL={nth(2).strftime('%Y%m%d')}T180000Z")


def test_occurrence_changes_are_instance_overrides(conn, user, connected, make_rule):
    import service.integration as integration
    created = make_rule()
    integration.push_series(conn, user.user_id, created.id)
    event_id = recurring_google.get_event_id(conn, user.user_id, created.id)

    recurring.cancel(conn, user.user_id, created.id, nth(0))
    recurring.move(conn, user.user_id, created.id, nth(1), at(nth(1), 7), at(nth(1), 8))

    cancelled = connected.instances[f"{event_id}_{nth(0).strftime('%Y%m%d')}T180000Z"]
    moved = connected.instances[f"{event_id}_{nth(1).strftime('%Y%m%d')}T180000Z"]
    assert cancelled["status"] == "cancelled"
    assert (moved["status"], moved["start"]["dateTime"]) == ("confirmed", f"{nth(1).isoformat()}T07:00:00")


def test_a_split_ends_the_old_event_and_creates_a_new_one(conn, user, connected, make_rule):
    import service.integration as integration
    created = make_rule(start_date=today() - timedelta(days=13))
    integration.push_series(conn, user.user_id, created.id)

    successor = recurring.modify(conn, created.id, RecurringTaskUpdate(start_time=time(7), end_time=time(8)), user.user_id)

    assert ";UNTIL=" in series_event(conn, user, connected, created.id)["recurrence"][0]
    assert series_event(conn, user, connected, successor.id)["start"]["dateTime"].endswith("T07:00:00")


def test_deleting_an_unstarted_series_deletes_its_event(conn, user, connected, make_rule):
    import service.integration as integration
    created = make_rule()
    integration.push_series(conn, user.user_id, created.id)
    event_id = recurring_google.get_event_id(conn, user.user_id, created.id)

    recurring.delete(conn, created.id, user.user_id)

    assert ("delete", event_id) in connected.calls
    assert event_id not in connected.store


def test_migrate_google_cleans_up_and_pushes_series(conn, user, connected, make_rule):
    created = make_rule()
    connected.store["old-occurrence"] = {"id": "old-occurrence"}
    with conn:
        conn.execute("INSERT INTO recurring_google_cleanup (user_id, google_event_id) VALUES (%s, 'old-occurrence')",
                     (user.user_id,))

    assert recurring.migrate_google() == {"deleted": 1, "pushed": 1}

    assert "old-occurrence" not in connected.store
    assert recurring_google.get_event_id(conn, user.user_id, created.id)
    assert recurring.migrate_google() == {"deleted": 0, "pushed": 0}


# --- Google -> K. ---------------------------------------------------------------

def google(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def sync(conn, user):
    import service.integration as integration
    return integration.sync_google_changes(conn, user.user_id)


@pytest.fixture
def pushed(conn, user, connected, make_rule):
    """A series pushed to Google; returns (rule, its Google event id)."""
    import service.integration as integration
    created = make_rule()
    integration.push_series(conn, user.user_id, created.id)
    return created, recurring_google.get_event_id(conn, user.user_id, created.id)


def instance(event_id, day, status="confirmed", start=None, end=None):
    original = at(day, 18)
    event = {"id": f"{event_id}_{day.strftime('%Y%m%d')}T180000Z", "recurringEventId": event_id,
             "originalStartTime": {"dateTime": google(original)}, "status": status,
             "updated": google(datetime.now(UTC))}
    if start is not None:
        event["start"], event["end"] = {"dateTime": google(start)}, {"dateTime": google(end)}
    return event


def test_listing_asks_for_series_not_instances(conn, user, connected):
    calls = []
    original = connected.list

    def list_(**params):
        calls.append(params)
        return original(**params)

    connected.list = list_
    sync(conn, user)
    assert calls[0]["singleEvents"] is False


def test_an_instance_moved_in_google_becomes_a_moved_exception(conn, user, connected, pushed):
    created, event_id = pushed
    connected.changes = [instance(event_id, nth(1), start=at(nth(1), 7), end=at(nth(1), 8))]

    assert sync(conn, user) == {"occurrence_moved": 1}

    [exception] = exceptions_data.get_for_rule(conn, user.user_id, created.id)
    assert (exception.occurrence_date, exception.kind, exception.new_start_time) == (nth(1), "moved", at(nth(1), 7))


def test_an_instance_deleted_in_google_becomes_a_cancelled_exception(conn, user, connected, pushed):
    created, event_id = pushed
    connected.changes = [instance(event_id, nth(0), status="cancelled")]

    assert sync(conn, user) == {"occurrence_cancelled": 1}
    assert nth(0) not in [o.occurrence_date for o in upcoming(conn, user)]


def test_echoes_of_our_own_pushes_change_nothing(conn, user, connected, pushed):
    created, event_id = pushed
    recurring.move(conn, user.user_id, created.id, nth(1), at(nth(1), 7), at(nth(1), 8))
    connected.changes = [connected.store[event_id], instance(event_id, nth(1), start=at(nth(1), 7), end=at(nth(1), 8))]

    assert sync(conn, user) == {"unchanged": 2}
    assert len(connected.called("insert")) == 1


def test_a_series_edited_in_google_is_overwritten_with_ours(conn, user, connected, pushed):
    created, event_id = pushed
    edited = {**connected.store[event_id], "summary": "Renamed in Google"}
    connected.changes = [edited]

    assert sync(conn, user) == {"pushed": 1}
    assert connected.store[event_id]["summary"] == "Gym"


def test_a_series_deleted_in_google_ends_it(conn, user, connected, pushed):
    created, event_id = pushed
    connected.changes = [{"id": event_id, "status": "cancelled"}]

    assert sync(conn, user) == {"series_ended": 1}
    # It hadn't started, so it's gone, and nothing was pushed back.
    with pytest.raises(Missing):
        recurring_data.get_one(conn, created.id, user.user_id)
    assert len(connected.called("insert")) == 1


def test_a_weekly_series_made_in_google_is_imported(conn, user, connected):
    connected.changes = [{
        "id": "theirs", "status": "confirmed", "summary": "Yoga", "updated": google(datetime.now(UTC)),
        "start": {"dateTime": "%sT09:00:00+01:00" % nth(0).isoformat(), "timeZone": "Europe/Paris"},
        "end": {"dateTime": "%sT10:00:00+01:00" % nth(0).isoformat(), "timeZone": "Europe/Paris"},
        "recurrence": [f"RRULE:FREQ=WEEKLY;BYDAY={['MO','TU','WE','TH','FR','SA','SU'][nth(0).weekday()]}"],
    }]

    assert sync(conn, user) == {"imported_series": 1}

    [imported] = recurring_data.get_all(conn, user.user_id)
    assert (imported.title, imported.day_of_week, imported.start_time, imported.timezone, imported.fixed) == (
        "Yoga", nth(0).weekday(), time(9), "Europe/Paris", True)
    assert recurring_google.get_recurring_task_id(conn, user.user_id, "theirs") == imported.id


def test_other_recurrence_patterns_are_skipped(conn, user, connected):
    base = {"status": "confirmed", "summary": "Standup", "updated": google(datetime.now(UTC)),
            "start": {"dateTime": google(at(nth(0), 9))}, "end": {"dateTime": google(at(nth(0), 10))}}
    connected.changes = [
        {**base, "id": "daily", "recurrence": ["RRULE:FREQ=DAILY"]},
        {**base, "id": "mwf", "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR"]},
        {**base, "id": "fortnightly", "recurrence": ["RRULE:FREQ=WEEKLY;INTERVAL=2"]},
    ]

    assert sync(conn, user) == {"skipped": 3}
    assert recurring_data.get_all(conn, user.user_id) == []
