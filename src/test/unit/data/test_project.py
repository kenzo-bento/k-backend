from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

import data.project as project_data
from error import Missing
from model.project import ProjectCreate, ProjectUpdate

UTC = timezone.utc


def new(name="Thesis", **fields) -> ProjectCreate:
    return ProjectCreate(name=name, **fields)


def create(conn, user_id, project=None, timezone_name=None):
    with conn:
        return project_data.create(conn, project or new(), user_id, timezone_name)


def test_create_and_read_back(conn, user):
    before = datetime.now(UTC)
    created = create(conn, user.user_id, new(description="Chapters 1-3", priority=5,
                                             estimated_total_hours=40))

    assert project_data.get_one(conn, created.id, user.user_id) == created
    assert (created.name, created.description, created.priority) == ("Thesis", "Chapters 1-3", 5)
    assert created.estimated_total_hours == 40
    assert created.is_active is True
    assert created.deadline is None
    assert before - timedelta(seconds=1) <= created.created_at <= datetime.now(UTC)
    assert created.updated_at == created.created_at


def test_create_uses_model_defaults(conn, user):
    created = create(conn, user.user_id)
    assert (created.priority, created.is_active) == (3, True)


def test_offset_less_deadline_is_read_in_the_users_timezone(conn, user):
    local = datetime(2027, 1, 15, 23, 0)
    created = create(conn, user.user_id, new(deadline=local), "America/New_York")
    assert created.deadline == local.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)


def test_deadline_with_an_offset_is_kept(conn, user):
    deadline = datetime(2027, 1, 15, 9, 0, tzinfo=UTC)
    assert create(conn, user.user_id, new(deadline=deadline), "Asia/Tokyo").deadline == deadline


def test_get_all_is_scoped_to_the_user(conn, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    create(conn, alice.user_id, new("A1"))
    create(conn, alice.user_id, new("A2"))
    create(conn, bob.user_id, new("B1"))

    assert sorted(p.name for p in project_data.get_all(conn, alice.user_id)) == ["A1", "A2"]
    assert [p.name for p in project_data.get_all(conn, bob.user_id)] == ["B1"]


def test_get_one_of_another_users_project_is_missing(conn, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    project = create(conn, alice.user_id)
    with pytest.raises(Missing):
        project_data.get_one(conn, project.id, bob.user_id)


def test_modify_changes_only_given_fields(conn, user):
    project = create(conn, user.user_id, new(priority=5, is_active=True, description="old"))

    with conn:
        modified = project_data.modify(conn, project.id, ProjectUpdate(name="Thesis v2"), user.user_id)

    assert modified.name == "Thesis v2"
    assert (modified.priority, modified.is_active, modified.description) == (5, True, "old")
    assert modified.created_at == project.created_at
    assert modified.updated_at >= project.updated_at


def test_modify_can_clear_optional_fields(conn, user):
    project = create(conn, user.user_id, new(description="old", deadline=datetime(2027, 1, 1, tzinfo=UTC),
                                             estimated_total_hours=10))
    update = ProjectUpdate(description=None, deadline=None, estimated_total_hours=None)

    with conn:
        modified = project_data.modify(conn, project.id, update, user.user_id)

    assert (modified.description, modified.deadline, modified.estimated_total_hours) == (None, None, None)


def test_modify_ignores_nulls_for_required_fields(conn, user):
    project = create(conn, user.user_id, new(priority=4))
    update = ProjectUpdate(name=None, priority=None, is_active=False)

    with conn:
        modified = project_data.modify(conn, project.id, update, user.user_id)

    assert (modified.name, modified.priority, modified.is_active) == ("Thesis", 4, False)


def test_modify_reads_deadline_in_the_users_timezone(conn, user):
    project = create(conn, user.user_id)
    local = datetime(2027, 6, 1, 9, 0)
    with conn:
        modified = project_data.modify(conn, project.id, ProjectUpdate(deadline=local), user.user_id,
                                       "Europe/Berlin")
    assert modified.deadline == local.replace(tzinfo=ZoneInfo("Europe/Berlin")).astimezone(UTC)


def test_modify_with_no_fields_raises(conn, user):
    project = create(conn, user.user_id)
    with pytest.raises(ValueError):
        project_data.modify(conn, project.id, ProjectUpdate(), user.user_id)


def test_modify_missing_or_another_users_project_raises(conn, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    project = create(conn, alice.user_id)
    with pytest.raises(Missing):
        project_data.modify(conn, 999, ProjectUpdate(name="x"), alice.user_id)
    with pytest.raises(Missing):
        project_data.modify(conn, project.id, ProjectUpdate(name="x"), bob.user_id)
    assert project_data.get_one(conn, project.id, alice.user_id).name == "Thesis"


def test_delete(conn, user):
    project = create(conn, user.user_id)
    with conn:
        assert project_data.delete(conn, project.id, user.user_id) is True
    with pytest.raises(Missing):
        project_data.get_one(conn, project.id, user.user_id)


def test_delete_missing_or_another_users_project_raises(conn, make_user):
    alice, bob = make_user("alice"), make_user("bob")
    project = create(conn, alice.user_id)
    with pytest.raises(Missing):
        project_data.delete(conn, 999, alice.user_id)
    with pytest.raises(Missing):
        project_data.delete(conn, project.id, bob.user_id)
    assert project_data.get_one(conn, project.id, alice.user_id)


@pytest.mark.parametrize("fields", [{"priority": 0}, {"priority": 6}, {"estimated_total_hours": -1}])
def test_model_rejects_out_of_range_values(fields):
    with pytest.raises(ValidationError):
        ProjectCreate(name="x", **fields)
    with pytest.raises(ValidationError):
        ProjectUpdate(**fields)
