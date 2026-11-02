from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

import data.habit as habit_data
from error import Missing
from model.habit import HabitCreate, HabitUpdate

UTC = timezone.utc


def create(conn, user_id, name="Run", **fields):
    with conn:
        return habit_data.create(conn, HabitCreate(name=name, **fields), user_id)


def test_create_and_read_back(conn, user):
    before = datetime.now(UTC)
    created = create(conn, user.user_id, description="5k", target_duration=30, target_days=[0, 2, 4])

    assert habit_data.get_one(conn, created.id, user.user_id) == created
    assert (created.name, created.description, created.target_duration) == ("Run", "5k", 30)
    assert created.target_days == [0, 2, 4]
    assert created.is_active is True
    assert before - timedelta(seconds=1) <= created.created_at <= datetime.now(UTC)
    assert created.updated_at == created.created_at


def test_optional_fields_default_to_none(conn, user):
    created = create(conn, user.user_id)
    assert (created.description, created.target_duration, created.target_days) == (None, None, None)


def test_empty_target_days_round_trips(conn, user):
    assert create(conn, user.user_id, target_days=[]).target_days == []


def test_inactive_habit(conn, user):
    assert create(conn, user.user_id, is_active=False).is_active is False


def test_get_all_is_scoped_to_the_user(conn, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    create(conn, alice.user_id, "Run")
    create(conn, alice.user_id, "Read")
    create(conn, bob.user_id, "Swim")

    assert sorted(h.name for h in habit_data.get_all(conn, alice.user_id)) == ["Read", "Run"]
    assert [h.name for h in habit_data.get_all(conn, bob.user_id)] == ["Swim"]


def test_get_one_of_another_users_habit_is_missing(conn, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    habit = create(conn, alice.user_id)
    with pytest.raises(Missing):
        habit_data.get_one(conn, habit.id, bob.user_id)


def test_delete(conn, user):
    habit = create(conn, user.user_id)
    kept = create(conn, user.user_id, "Read")

    with conn:
        assert habit_data.delete(conn, habit.id, user.user_id) is True

    with pytest.raises(Missing):
        habit_data.get_one(conn, habit.id, user.user_id)
    assert habit_data.get_all(conn, user.user_id) == [kept]


def test_delete_missing_or_another_users_habit_raises(conn, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    habit = create(conn, alice.user_id)
    with pytest.raises(Missing):
        habit_data.delete(conn, 999, alice.user_id)
    with pytest.raises(Missing):
        habit_data.delete(conn, habit.id, bob.user_id)
    assert habit_data.get_one(conn, habit.id, alice.user_id)


def test_table_has_no_target_frequency(conn):
    columns = [row[0] for row in conn.execute(
        "select column_name from information_schema.columns"
        " where table_schema = current_schema() and table_name = %s order by ordinal_position",
        ('habit',),
    )]
    assert "target_frequency" not in columns


@pytest.mark.parametrize("fields", [{"target_days": [7]}, {"target_days": [-1]}, {"target_duration": 0}])
def test_model_rejects_bad_values(fields):
    with pytest.raises(ValidationError):
        HabitCreate(name="x", **fields)
    with pytest.raises(ValidationError):
        HabitUpdate(**fields)
