from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

import data.progress as progress_data
import data.project as project_data
from error import Missing
from model.progress import ProjectProgressCreate, ProjectProgressUpdate
from model.project import ProjectCreate

UTC = timezone.utc
START = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)


@pytest.fixture
def make_project(conn):
    def make(user_id, name="Thesis"):
        with conn:
            return project_data.create(conn, ProjectCreate(name=name), user_id)

    return make


def entry(project_id, hours=0, **fields) -> ProjectProgressCreate:
    return ProjectProgressCreate(project_id=project_id, timestamp=START + timedelta(hours=hours),
                                 completed_work=fields.pop("completed_work", "Outline"), **fields)


def add(conn, user_id, progress, timezone_name=None):
    with conn:
        return progress_data.create(conn, progress, user_id, timezone_name)


def test_create_and_read_back(conn, user, make_project):
    project = make_project(user.user_id)

    created = add(conn, user.user_id, entry(project.id, hours_spent=2.5, progress_notes="went well",
                                            estimated_remaining_hours=30))

    assert created.id is not None
    assert (created.project_id, created.timestamp, created.completed_work) == (project.id, START, "Outline")
    assert (created.hours_spent, created.progress_notes, created.estimated_remaining_hours) == (2.5, "went well", 30)
    assert progress_data.get_by_project(conn, project.id, user.user_id) == [created]


def test_offset_less_timestamp_is_read_in_the_users_timezone(conn, user, make_project):
    project = make_project(user.user_id)
    local = datetime(2027, 1, 15, 23, 0)
    progress = ProjectProgressCreate(project_id=project.id, timestamp=local, completed_work="x")

    created = add(conn, user.user_id, progress, "America/New_York")

    assert created.timestamp == local.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)


def test_create_for_another_users_project_is_missing(conn, make_user, make_project):
    alice, bob = make_user("alice"), make_user("bob")
    project = make_project(alice.user_id)

    with pytest.raises(Missing):
        add(conn, bob.user_id, entry(project.id))
    with pytest.raises(Missing):
        add(conn, alice.user_id, entry(999))
    assert progress_data.get_by_project(conn, project.id, alice.user_id) == []


def test_get_by_project_is_oldest_first_and_per_project(conn, user, make_project):
    thesis, side = make_project(user.user_id, "Thesis"), make_project(user.user_id, "Side")
    add(conn, user.user_id, entry(thesis.id, hours=5, completed_work="later"))
    add(conn, user.user_id, entry(thesis.id, hours=1, completed_work="earlier"))
    add(conn, user.user_id, entry(side.id, completed_work="other project"))

    work = [p.completed_work for p in progress_data.get_by_project(conn, thesis.id, user.user_id)]
    assert work == ["earlier", "later"]


def test_get_by_project_of_another_users_project_is_missing(conn, make_user, make_project):
    alice, bob = make_user("alice"), make_user("bob")
    project = make_project(alice.user_id)
    with pytest.raises(Missing):
        progress_data.get_by_project(conn, project.id, bob.user_id)


def test_delete_by_project_removes_only_that_projects_entries(conn, user, make_project):
    thesis, side = make_project(user.user_id, "Thesis"), make_project(user.user_id, "Side")
    add(conn, user.user_id, entry(thesis.id))
    add(conn, user.user_id, entry(thesis.id, hours=1))
    kept = add(conn, user.user_id, entry(side.id))

    with conn:
        assert progress_data.delete_by_project(conn, thesis.id, user.user_id) == 2

    assert progress_data.get_by_project(conn, thesis.id, user.user_id) == []
    assert progress_data.get_by_project(conn, side.id, user.user_id) == [kept]


def test_delete_by_project_with_no_entries_returns_zero(conn, user, make_project):
    project = make_project(user.user_id)
    with conn:
        assert progress_data.delete_by_project(conn, project.id, user.user_id) == 0


def test_delete_by_project_of_another_users_project_is_missing(conn, make_user, make_project):
    alice, bob = make_user("alice"), make_user("bob")
    project = make_project(alice.user_id)
    add(conn, alice.user_id, entry(project.id))

    with pytest.raises(Missing):
        progress_data.delete_by_project(conn, project.id, bob.user_id)
    assert len(progress_data.get_by_project(conn, project.id, alice.user_id)) == 1


def test_delete_by_project_after_the_project_is_gone_is_missing(conn, user, make_project):
    # Order matters for the service: progress first, then the project.
    project = make_project(user.user_id)
    with conn:
        project_data.delete(conn, project.id, user.user_id)
    with pytest.raises(Missing):
        progress_data.delete_by_project(conn, project.id, user.user_id)


def test_update_model_fields_are_all_optional():
    assert ProjectProgressUpdate(hours_spent=1).model_dump(exclude_unset=True) == {"hours_spent": 1}


@pytest.mark.parametrize("fields", [{"hours_spent": -1}, {"estimated_remaining_hours": -0.5}])
def test_model_rejects_negative_hours(fields):
    with pytest.raises(ValidationError):
        ProjectProgressCreate(project_id=1, timestamp=START, completed_work="x", **fields)
