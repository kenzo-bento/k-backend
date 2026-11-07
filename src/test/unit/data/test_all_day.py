from datetime import date, time

import pytest
from psycopg import errors
from pydantic import ValidationError

import data.all_day as all_day_data
from error import Missing
from model.all_day import AllDayTaskCreate, AllDayTaskUpdate


def new(name="Mom's birthday", start=date(2027, 3, 6), **fields):
    return AllDayTaskCreate(name=name, start_date=start, category=fields.pop("category", "personal"), **fields)


def create(conn, user_id, *tasks):
    with conn:
        return all_day_data.create(conn, list(tasks) or [new()], user_id)


def test_create_and_read_back(conn, user):
    [created] = create(conn, user.user_id, new(end_date=date(2027, 3, 8), fixed=True))

    assert all_day_data.get_one(conn, created.id, user.user_id) == created
    assert created.kind == "all_day"
    assert (created.start_date, created.end_date) == (date(2027, 3, 6), date(2027, 3, 8))
    assert (created.fixed, created.completed, created.priority) == (True, False, 3)
    assert (created.reminder_enabled, created.reminder_time) == (True, time(9))


def test_end_date_defaults_to_the_start(conn, user):
    [created] = create(conn, user.user_id)
    assert created.end_date == created.start_date


def test_end_before_start_is_refused_by_the_model_and_the_database(conn, user):
    with pytest.raises(ValidationError):
        new(end_date=date(2027, 3, 5))
    with pytest.raises(errors.CheckViolation):
        with conn:
            conn.execute(
                """INSERT INTO all_day_task (user_id, name, start_date, end_date, category, created_at, updated_at)
                   VALUES (%s, 'x', '2027-03-06', '2027-03-05', 'work', now(), now())""",
                (user.user_id,),
            )


def test_range_is_inclusive_and_scoped_to_the_user(conn, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    create(conn, alice.user_id,
           new("Before", date(2027, 3, 1)),
           new("Trip", date(2027, 3, 4), end_date=date(2027, 3, 10)),
           new("First day", date(2027, 3, 6)),
           new("Last day", date(2027, 3, 8)),
           new("After", date(2027, 3, 9)))
    create(conn, bob.user_id, new("Bob's", date(2027, 3, 7)))

    names = [t.name for t in all_day_data.get_range(conn, alice.user_id, date(2027, 3, 6), date(2027, 3, 8))]
    assert names == ["Trip", "First day", "Last day"]


def test_modify_checks_dates_against_the_stored_ones(conn, user):
    [created] = create(conn, user.user_id, new(end_date=date(2027, 3, 7)))

    with pytest.raises(ValueError):
        with conn:
            all_day_data.modify(conn, created.id, AllDayTaskUpdate(start_date=date(2027, 3, 9)), user.user_id)

    with conn:
        moved = all_day_data.modify(conn, created.id, AllDayTaskUpdate(name="Party", completed=True), user.user_id)
    assert (moved.name, moved.completed, moved.start_date) == ("Party", True, date(2027, 3, 6))
    assert moved.updated_at >= created.updated_at


def test_modify_and_get_someone_elses_task_is_missing(conn, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    [created] = create(conn, alice.user_id)
    with pytest.raises(Missing):
        all_day_data.get_one(conn, created.id, bob.user_id)
    with pytest.raises(Missing):
        with conn:
            all_day_data.modify(conn, created.id, AllDayTaskUpdate(name="x"), bob.user_id)


def test_archive_deletes_and_records(conn, user):
    [created] = create(conn, user.user_id)
    with conn:
        archived = all_day_data.archive(conn, created.id, user.user_id)

    assert archived == created
    with pytest.raises(Missing):
        all_day_data.get_one(conn, created.id, user.user_id)
    row = conn.execute("select name, start_date from xall_day_task where id = %s", (created.id,)).fetchone()
    assert row == ("Mom's birthday", date(2027, 3, 6))


def test_project_must_belong_to_the_user(conn, user):
    with pytest.raises(Missing):
        create(conn, user.user_id, new(project_id=999_999))
