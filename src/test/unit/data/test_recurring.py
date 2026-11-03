from datetime import date, time

import pytest
from psycopg import errors
from pydantic import ValidationError

import data.recurring as recurring_data
from error import Missing
from model.task import RecurringTaskCreate, RecurringTaskUpdate


def new(title="Gym", **fields):
    values = dict(title=title, day_of_week=0, start_time=time(18), end_time=time(19), fixed=True,
                  start_date=date(2027, 1, 4), category="personal", timezone="Europe/London")
    values.update(fields)
    return RecurringTaskCreate(**values)


def create(conn, user_id, *tasks):
    with conn:
        return recurring_data.create(conn, list(tasks) or [new()], user_id)


def test_create_and_read_back(conn, user):
    [created] = create(conn, user.user_id, new(end_date=date(2027, 6, 28)))

    assert recurring_data.get_one(conn, created.id, user.user_id) == created
    assert (created.title, created.day_of_week, created.fixed, created.category) == ("Gym", 0, True, "personal")
    assert (created.start_time, created.end_time) == (time(18), time(19))
    assert (created.start_date, created.end_date) == (date(2027, 1, 4), date(2027, 6, 28))
    assert created.timezone == "Europe/London"


def test_times_are_stored_as_wall_clock_not_converted(conn, user):
    [created] = create(conn, user.user_id, new(start_time=time(7, 30), end_time=time(8, 15),
                                               timezone="America/New_York"))
    stored = recurring_data.get_one(conn, created.id, user.user_id)
    assert (stored.start_time, stored.end_time, stored.timezone) == (time(7, 30), time(8, 15), "America/New_York")


def test_create_a_batch(conn, user):
    created = create(conn, user.user_id, new("Gym"), new("Choir", day_of_week=2))
    assert [t.title for t in created] == ["Gym", "Choir"]
    assert len({t.id for t in created}) == 2


def test_open_ended_by_default(conn, user):
    [created] = create(conn, user.user_id)
    assert created.end_date is None


def test_get_all_is_in_week_order_and_scoped_to_the_user(conn, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    create(conn, alice.user_id,
           new("Friday", day_of_week=4),
           new("Monday late", day_of_week=0, start_time=time(20), end_time=time(21)),
           new("Monday early", day_of_week=0, start_time=time(6), end_time=time(7)))
    create(conn, bob.user_id, new("Bob's"))

    assert [t.title for t in recurring_data.get_all(conn, alice.user_id)] == ["Monday early", "Monday late", "Friday"]
    assert [t.title for t in recurring_data.get_all(conn, bob.user_id)] == ["Bob's"]


def test_another_users_recurring_task_is_missing(conn, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    [task] = create(conn, alice.user_id)

    with pytest.raises(Missing):
        recurring_data.get_one(conn, task.id, bob.user_id)
    with pytest.raises(Missing):
        recurring_data.modify(conn, task.id, RecurringTaskUpdate(title="hijacked"), bob.user_id)
    with pytest.raises(Missing):
        recurring_data.delete(conn, task.id, bob.user_id)
    assert recurring_data.get_one(conn, task.id, alice.user_id).title == "Gym"


def test_modify_changes_only_given_fields(conn, user):
    [task] = create(conn, user.user_id)
    with conn:
        modified = recurring_data.modify(conn, task.id, RecurringTaskUpdate(title="Swim", day_of_week=3),
                                         user.user_id)

    assert (modified.title, modified.day_of_week) == ("Swim", 3)
    assert modified.model_dump(exclude={"title", "day_of_week"}) == task.model_dump(exclude={"title", "day_of_week"})
    assert recurring_data.get_one(conn, task.id, user.user_id) == modified


def test_modify_ignores_nulls_but_can_clear_the_end_date(conn, user):
    [task] = create(conn, user.user_id, new(end_date=date(2027, 3, 1)))
    with conn:
        modified = recurring_data.modify(conn, task.id, RecurringTaskUpdate(title=None, end_date=None),
                                         user.user_id)
    assert (modified.title, modified.end_date) == ("Gym", None)


def test_modify_with_no_fields_raises(conn, user):
    [task] = create(conn, user.user_id)
    with pytest.raises(ValueError):
        recurring_data.modify(conn, task.id, RecurringTaskUpdate(), user.user_id)


def test_modify_missing_task(conn, user):
    with pytest.raises(Missing):
        recurring_data.modify(conn, 999, RecurringTaskUpdate(title="x"), user.user_id)


def test_delete(conn, user):
    [task] = create(conn, user.user_id)
    with conn:
        assert recurring_data.delete(conn, task.id, user.user_id) is True
    with pytest.raises(Missing):
        recurring_data.get_one(conn, task.id, user.user_id)
    with pytest.raises(Missing):
        recurring_data.delete(conn, task.id, user.user_id)


def test_day_of_week_must_be_a_weekday_index():
    with pytest.raises(ValidationError):
        new(day_of_week=7)
    with pytest.raises(ValidationError):
        RecurringTaskUpdate(day_of_week=-1)


def test_end_date_before_start_date_is_rejected_by_the_table(conn, user):
    with pytest.raises(errors.CheckViolation):
        create(conn, user.user_id, new(start_date=date(2027, 2, 1), end_date=date(2027, 1, 1)))
