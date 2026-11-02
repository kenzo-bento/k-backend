from datetime import time

import pytest
from pydantic import ValidationError

import data.profile as profile_data
from error import Duplicate, Missing
from model.profile import ProfileCreate, ProfileUpdate, ProfilerUpdate


def profile(**overrides) -> ProfileCreate:
    values = {"wake_time": time(7, 0), "sleep_time": time(23, 0),
              "focus_time": "mornings", "focus_length": 50}
    return ProfileCreate(**{**values, **overrides})


def test_create_and_get(conn, user):
    with conn:
        created = profile_data.create(profile(), conn, user.user_id)

    assert created.wake_time == time(7, 0)
    assert profile_data.get(conn, user.user_id) == created


def test_create_twice_is_duplicate(conn, user):
    with conn:
        profile_data.create(profile(), conn, user.user_id)
    with pytest.raises(Duplicate):
        profile_data.create(profile(), conn, user.user_id)


def test_get_missing(conn, user):
    with pytest.raises(Missing):
        profile_data.get(conn, user.user_id)


def test_modify_changes_only_given_fields(conn, user):
    with conn:
        profile_data.create(profile(), conn, user.user_id)
        updated = profile_data.modify(conn, ProfileUpdate(wake_time=time(6, 30)), user.user_id)

    assert updated.wake_time == time(6, 30)
    assert updated.sleep_time == time(23, 0)
    assert updated.focus_length == 50


def test_modify_requires_a_field(conn, user):
    with conn:
        profile_data.create(profile(), conn, user.user_id)
    with pytest.raises(ValueError):
        profile_data.modify(conn, ProfileUpdate(), user.user_id)


def test_modify_missing(conn, user):
    with pytest.raises(Missing):
        profile_data.modify(conn, ProfileUpdate(focus_length=30), user.user_id)


def test_delete(conn, user):
    with conn:
        profile_data.create(profile(), conn, user.user_id)
        assert profile_data.delete(conn, user.user_id) is True
    with pytest.raises(Missing):
        profile_data.delete(conn, user.user_id)


# --- routine and model_notes ---------------------------------------------------

def test_routine_is_stored_and_model_notes_start_null(conn, user):
    with conn:
        created = profile_data.create(profile(routine="Gym Mon/Wed at 6pm"), conn, user.user_id)

    assert created.routine == "Gym Mon/Wed at 6pm"
    assert created.model_notes is None


def test_routine_is_optional(conn, user):
    with conn:
        created = profile_data.create(profile(), conn, user.user_id)
    assert (created.routine, created.model_notes) == (None, None)


def test_user_can_update_and_clear_routine(conn, user):
    with conn:
        profile_data.create(profile(routine="old"), conn, user.user_id)
        updated = profile_data.modify(conn, ProfileUpdate(routine="new"), user.user_id)
        assert updated.routine == "new"
        cleared = profile_data.modify(conn, ProfileUpdate(routine=None), user.user_id)
    assert cleared.routine is None
    assert cleared.focus_length == 50


def test_profiler_update_writes_model_notes_only(conn, user):
    with conn:
        profile_data.create(profile(routine="mine"), conn, user.user_id)
        updated = profile_data.modify(conn, ProfilerUpdate(model_notes="- Late starts on Mondays"), user.user_id)

    assert updated.model_notes == "- Late starts on Mondays"
    assert updated.routine == "mine"


def test_null_for_a_required_field_is_ignored(conn, user):
    with conn:
        profile_data.create(profile(), conn, user.user_id)
        updated = profile_data.modify(conn, ProfilerUpdate(wake_time=None, focus_length=40), user.user_id)
    assert (updated.wake_time, updated.focus_length) == (time(7, 0), 40)


def test_users_cannot_set_model_notes_and_the_profiler_cannot_set_routine():
    assert "model_notes" not in ProfileCreate.model_fields
    assert "model_notes" not in ProfileUpdate.model_fields
    assert "routine" not in ProfilerUpdate.model_fields


def test_routine_length_is_capped():
    with pytest.raises(ValidationError):
        profile(routine="x" * 2001)
    with pytest.raises(ValidationError):
        ProfileUpdate(routine="x" * 2001)
    with pytest.raises(ValidationError):
        ProfilerUpdate(model_notes="x" * 4001)


def test_profile_table_ends_with_routine_and_model_notes(conn):
    # row_to_model reads ``select *`` rows by position.
    columns = [row[0] for row in conn.execute(
        "select column_name from information_schema.columns"
        " where table_schema = current_schema() and table_name = %s order by ordinal_position",
        ('profile',),
    )]
    assert columns[-2:] == ["routine", "model_notes"]
