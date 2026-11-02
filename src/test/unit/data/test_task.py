import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import data.project as project_data
import data.task as task_data
from error import Missing
from model.project import ProjectCreate
from model.task import TaskCreate, TaskUpdate

UTC = timezone.utc


def test_create_returns_tasks_with_ids_and_reads_back(conn, user, now):
    start = now + timedelta(days=1)
    new = TaskCreate(name="Essay", start_time=start, end_time=start + timedelta(hours=2),
                     priority=4, fixed=False, category="work")

    with conn:
        [created] = task_data.create(conn, [new], user.user_id)

    stored = task_data.get_one(conn, created.id, user.user_id)
    assert stored.name == "Essay"
    assert stored.start_time == start
    assert stored.end_time == start + timedelta(hours=2)
    assert stored.completed is False
    assert stored.source is None


def test_offset_less_times_are_read_in_the_users_timezone(conn, user):
    # 23:00 in New York is 03:00 or 04:00 UTC the next day, never 23:00 UTC.
    local = datetime(2027, 1, 15, 23, 0)
    new = TaskCreate(name="Late", start_time=local, end_time=local + timedelta(hours=1),
                     priority=3, fixed=False, category="personal")

    with conn:
        [created] = task_data.create(conn, [new], user.user_id, "America/New_York")

    stored = task_data.get_one(conn, created.id, user.user_id)
    assert stored.start_time == local.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)


def test_create_sets_updated_at_to_now_by_default(conn, user, make_task):
    before = datetime.now(UTC)
    task = make_task(user.user_id)
    stored = task_data.get_one(conn, task.id, user.user_id)
    assert before - timedelta(seconds=1) <= stored.updated_at <= datetime.now(UTC)


def test_create_accepts_explicit_updated_at_and_source(conn, user, make_task, now):
    stamp = now - timedelta(days=3)
    task = make_task(user.user_id, updated_at=stamp, source="google-event-1")
    stored = task_data.get_one(conn, task.id, user.user_id)
    assert stored.updated_at == stamp
    assert stored.source == "google-event-1"


def test_get_all_is_scoped_to_the_user(conn, make_user, make_task):
    alice, bob = make_user("alice"), make_user("bob")
    make_task(alice.user_id, "A1")
    make_task(alice.user_id, "A2")
    make_task(bob.user_id, "B1")

    assert sorted(t.name for t in task_data.get_all(conn, alice.user_id)) == ["A1", "A2"]
    assert [t.name for t in task_data.get_all(conn, bob.user_id)] == ["B1"]


def test_get_one_of_another_users_task_is_missing(conn, make_user, make_task):
    alice, bob = make_user("alice"), make_user("bob")
    task = make_task(alice.user_id)
    with pytest.raises(Missing):
        task_data.get_one(conn, task.id, bob.user_id)


def test_get_previous_week_filters_and_sorts(conn, user, make_task):
    make_task(user.user_id, "upcoming", hours=5)
    make_task(user.user_id, "two days ago", hours=-48)
    make_task(user.user_id, "yesterday", hours=-24)
    make_task(user.user_id, "last month", hours=-24 * 30)
    make_task(user.user_id, "running now", hours=-0.5, length=1)
    make_task(user.user_id, "started 8 days ago, ended 6 days ago", hours=-24 * 8, length=48)

    names = [t.name for t in task_data.get_previous_week(conn, user.user_id)]
    assert names == ["started 8 days ago, ended 6 days ago", "two days ago", "yesterday", "running now"]


def test_get_next_week_filters_and_sorts(conn, user, make_task):
    make_task(user.user_id, "past", hours=-5)
    make_task(user.user_id, "later", hours=48)
    make_task(user.user_id, "soon", hours=2)
    make_task(user.user_id, "next month", hours=24 * 30)
    make_task(user.user_id, "running now", hours=-0.5, length=1)

    names = [t.name for t in task_data.get_next_week(conn, user.user_id)]
    assert names == ["running now", "soon", "later"]


def test_modify_changes_only_given_fields_and_bumps_updated_at(conn, user, make_task, now):
    task = make_task(user.user_id, "Old name", updated_at=now - timedelta(days=1))

    with conn:
        modified = task_data.modify(conn, task.id, TaskUpdate(name="New name", fixed=True), user.user_id)

    assert modified.name == "New name"
    assert modified.fixed is True
    assert modified.start_time == task.start_time
    assert modified.updated_at > now - timedelta(minutes=1)


def test_modify_with_explicit_updated_at(conn, user, make_task, now):
    task = make_task(user.user_id)
    stamp = now + timedelta(hours=5)
    with conn:
        modified = task_data.modify(conn, task.id, TaskUpdate(fixed=False), user.user_id, updated_at=stamp)
    assert modified.updated_at == stamp


def test_modify_missing_task_raises(conn, user):
    with pytest.raises(Missing):
        task_data.modify(conn, 999, TaskUpdate(name="x", fixed=False), user.user_id)


def test_delete(conn, user, make_task):
    task = make_task(user.user_id)
    with conn:
        assert task_data.delete(conn, task.id, user.user_id) is True
    with pytest.raises(Missing):
        task_data.get_one(conn, task.id, user.user_id)


def test_delete_missing_task_raises(conn, user):
    with pytest.raises(Missing):
        task_data.delete(conn, 999, user.user_id)


def test_get_by_source(conn, user, make_task):
    imported = make_task(user.user_id, "Imported", source="evt-9")
    make_task(user.user_id, "Local")

    assert task_data.get_by_source(conn, user.user_id, "evt-9").id == imported.id
    assert task_data.get_by_source(conn, user.user_id, "evt-unknown") is None


def test_count_tasks(conn, user, make_task):
    make_task(user.user_id)
    make_task(user.user_id)
    assert task_data.count_tasks(conn, user.user_id) == 2


def test_create_tables_adds_source_to_an_old_task_table(tmp_path):
    old = sqlite3.connect(tmp_path / "old.db")
    old.execute("""
        CREATE TABLE task (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            name TEXT NOT NULL, start_time TEXT NOT NULL, end_time TEXT NOT NULL,
            completed INTEGER NOT NULL DEFAULT 0, priority INTEGER NOT NULL,
            fixed INTEGER NOT NULL DEFAULT 0, category TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    task_data.create_tables(old)

    columns = [row[1] for row in old.execute("PRAGMA table_info(task)")]
    assert columns[-2:] == ["source", "project_id"]
    old.close()


# --- project_id ----------------------------------------------------------------

def make_project(conn, user_id, name="Thesis"):
    with conn:
        return project_data.create(conn, ProjectCreate(name=name), user_id)


def new_task(now, name="Chapter", project_id=None, hours=24):
    start = now + timedelta(hours=hours)
    return TaskCreate(name=name, start_time=start, end_time=start + timedelta(hours=1),
                      priority=3, fixed=False, category="work", project_id=project_id)


def test_create_links_a_task_to_a_project(conn, user, now):
    project = make_project(conn, user.user_id)
    with conn:
        [created] = task_data.create(conn, [new_task(now, project_id=project.id)], user.user_id)

    assert created.project_id == project.id
    assert task_data.get_one(conn, created.id, user.user_id).project_id == project.id


def test_tasks_without_a_project_have_none(conn, user, make_task):
    task = make_task(user.user_id)
    assert task_data.get_one(conn, task.id, user.user_id).project_id is None


def test_create_with_another_users_project_is_missing(conn, make_user, now):
    alice, bob = make_user("alice"), make_user("bob")
    project = make_project(conn, alice.user_id)

    with pytest.raises(Missing):
        task_data.create(conn, [new_task(now, project_id=project.id)], bob.user_id)
    with pytest.raises(Missing):
        task_data.create(conn, [new_task(now, project_id=999)], bob.user_id)
    conn.rollback()
    assert task_data.get_all(conn, bob.user_id) == []


def test_modify_links_and_unlinks_a_project(conn, user, make_task):
    project = make_project(conn, user.user_id)
    task = make_task(user.user_id)

    with conn:
        linked = task_data.modify(conn, task.id, TaskUpdate(project_id=project.id, fixed=False), user.user_id)
    assert linked.project_id == project.id

    with conn:
        kept = task_data.modify(conn, task.id, TaskUpdate(name="Renamed", fixed=False), user.user_id)
    assert kept.project_id == project.id

    with conn:
        unlinked = task_data.modify(conn, task.id, TaskUpdate(project_id=None, fixed=False), user.user_id)
    assert unlinked.project_id is None


def test_modify_with_another_users_project_is_missing(conn, make_user, make_task):
    alice, bob = make_user("alice"), make_user("bob")
    project = make_project(conn, alice.user_id)
    task = make_task(bob.user_id)

    with pytest.raises(Missing):
        task_data.modify(conn, task.id, TaskUpdate(project_id=project.id, fixed=False), bob.user_id)
    assert task_data.get_one(conn, task.id, bob.user_id).project_id is None


def test_get_by_project(conn, make_user, now):
    alice, bob = make_user("alice"), make_user("bob")
    thesis, side = make_project(conn, alice.user_id), make_project(conn, alice.user_id, "Side")
    with conn:
        task_data.create(conn, [new_task(now, "Later", thesis.id, hours=48),
                                new_task(now, "Sooner", thesis.id, hours=24),
                                new_task(now, "Other", side.id),
                                new_task(now, "Loose")], alice.user_id)

    assert [t.name for t in task_data.get_by_project(conn, alice.user_id, thesis.id)] == ["Sooner", "Later"]
    assert task_data.get_by_project(conn, bob.user_id, thesis.id) == []


def test_unlink_project_keeps_the_tasks(conn, user, now, make_task):
    project = make_project(conn, user.user_id)
    loose = make_task(user.user_id, "Loose")
    with conn:
        linked = task_data.create(conn, [new_task(now, "A", project.id), new_task(now, "B", project.id, hours=30)],
                                  user.user_id)

    with conn:
        assert task_data.unlink_project(conn, user.user_id, project.id) == 2

    assert task_data.get_by_project(conn, user.user_id, project.id) == []
    for task in linked:
        stored = task_data.get_one(conn, task.id, user.user_id)
        assert stored.project_id is None
        assert stored.updated_at >= task.updated_at
    assert task_data.get_one(conn, loose.id, user.user_id).updated_at == loose.updated_at


@pytest.mark.parametrize("value, expected", [
    (datetime(2027, 1, 1, 12, 0), datetime(2027, 1, 1, 12, 0, tzinfo=UTC)),
    (datetime(2027, 1, 1, 12, 0, tzinfo=ZoneInfo("Asia/Tokyo")), datetime(2027, 1, 1, 3, 0, tzinfo=UTC)),
])
def test_stored_to_utc(value, expected):
    assert task_data.stored_to_utc(value) == expected


@pytest.mark.parametrize("value, expected", [
    # Offset-less: the user's wall clock.
    (datetime(2027, 1, 1, 12, 0), datetime(2027, 1, 1, 3, 0, tzinfo=UTC)),
    # Already an instant: only converted.
    (datetime(2027, 1, 1, 12, 0, tzinfo=UTC), datetime(2027, 1, 1, 12, 0, tzinfo=UTC)),
])
def test_request_to_utc(value, expected):
    assert task_data.request_to_utc(value, ZoneInfo("Asia/Tokyo")) == expected
