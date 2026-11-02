"""service.task: manual creates, edits and deletes, and their Google Calendar push."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import data.mapping as mapping
import data.task as task_data
import data.xtasks as xtasks
import service.task as task_service
from error import Missing, Overlap
from model.task import TaskCreate, TaskUpdate


def new_task(start, hours=1, name="New", **fields):
    return TaskCreate(name=name, start_time=start, end_time=start + timedelta(hours=hours),
                      priority=fields.get("priority", 3), fixed=fields.get("fixed", True),
                      category=fields.get("category", "work"))


# --- create --------------------------------------------------------------------

def test_create_stores_the_task(conn, user, now):
    created = task_service.create(conn, user.user_id, new_task(now + timedelta(days=1), name="Dentist"))

    stored = task_data.get_one(conn, created.id, user.user_id)
    assert (stored.name, stored.fixed, stored.completed) == ("Dentist", True, False)
    assert stored.start_time == now + timedelta(days=1)
    assert stored.source is None


def test_create_reads_offset_less_times_in_the_users_timezone(conn, user):
    local = datetime(2027, 3, 1, 9, 0)
    created = task_service.create(conn, user.user_id, new_task(local), "America/New_York")
    stored = task_data.get_one(conn, created.id, user.user_id)
    assert stored.start_time == local.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)


def test_create_refuses_an_overlap(conn, user, make_task, now):
    make_task(user.user_id, "Lab", hours=24, length=2)

    with pytest.raises(Overlap) as exc:
        task_service.create(conn, user.user_id, new_task(now + timedelta(hours=25)))

    assert exc.value.msg == 'Overlaps "Lab"'
    assert len(task_data.get_all(conn, user.user_id)) == 1


def test_create_allows_back_to_back_and_completed_tasks(conn, user, make_task, now):
    make_task(user.user_id, hours=24, length=1)
    done = make_task(user.user_id, hours=30, length=2)
    with conn:
        task_data.modify(conn, done.id, TaskUpdate(completed=True, fixed=False), user.user_id)

    task_service.create(conn, user.user_id, new_task(now + timedelta(hours=25)))
    task_service.create(conn, user.user_id, new_task(now + timedelta(hours=30)))

    assert len(task_data.get_all(conn, user.user_id)) == 4


def test_create_ignores_other_users_tasks(conn, make_user, make_task, now):
    alice, bob = make_user(), make_user()
    make_task(bob.user_id, hours=24)
    task_service.create(conn, alice.user_id, new_task(now + timedelta(hours=24)))


def test_create_pushes_to_google_when_connected(conn, user, now, fake_google, connect_google):
    connect_google(user.user_id)
    created = task_service.create(conn, user.user_id, new_task(now + timedelta(days=1), name="Dentist"))

    [(_, event_id, body)] = fake_google.called("insert")
    assert body["summary"] == "Dentist"
    assert mapping.get_google_event_id(conn, user.user_id, created.id) == event_id


def test_create_without_google_makes_no_calls(conn, user, now, fake_google):
    task_service.create(conn, user.user_id, new_task(now + timedelta(days=1)))
    assert fake_google.calls == []


# --- modify and delete ---------------------------------------------------------


def test_modify_without_google_only_writes(conn, user, make_task, fake_google):
    task = make_task(user.user_id, "Old")

    modified = task_service.modify(conn, task.id, TaskUpdate(name="New", fixed=False), user.user_id)

    assert modified.name == "New"
    assert task_data.get_one(conn, task.id, user.user_id).name == "New"
    assert fake_google.calls == []


def test_modify_pushes_to_google_when_connected(conn, user, make_task, fake_google, connect_google):
    connect_google(user.user_id)
    task = make_task(user.user_id, "Essay")

    task_service.modify(conn, task.id, TaskUpdate(name="Essay v2", fixed=False), user.user_id)

    [(_, event_id, body)] = fake_google.called("insert")
    assert body["summary"] == "Essay v2"
    assert mapping.get_google_event_id(conn, user.user_id, task.id) == event_id


def test_modify_missing_task(conn, user):
    with pytest.raises(Missing):
        task_service.modify(conn, 999, TaskUpdate(name="x", fixed=False), user.user_id)


def test_delete_archives_and_removes_google_event(conn, user, make_task, fake_google, connect_google):
    connect_google(user.user_id)
    task = make_task(user.user_id)
    task_service.modify(conn, task.id, TaskUpdate(fixed=False), user.user_id)
    event_id = mapping.get_google_event_id(conn, user.user_id, task.id)

    task_service.delete(conn, task.id, user.user_id)

    with pytest.raises(Missing):
        task_data.get_one(conn, task.id, user.user_id)
    assert xtasks.is_deleted_event(conn, user.user_id, event_id)
    assert fake_google.called("delete") == [("delete", event_id)]
    with pytest.raises(Missing):
        mapping.get_google_event_id(conn, user.user_id, task.id)


def test_delete_unlinked_task_does_not_call_google(conn, user, make_task, fake_google, connect_google):
    connect_google(user.user_id)
    task = make_task(user.user_id)

    task_service.delete(conn, task.id, user.user_id)

    assert fake_google.called("delete") == []
    assert conn.execute("select count(*) from xtasks").fetchone()[0] == 1


def test_delete_missing_task(conn, user):
    with pytest.raises(Missing):
        task_service.delete(conn, 999, user.user_id)


def test_get_wrappers(conn, user, make_task):
    task = make_task(user.user_id, hours=3)
    assert task_service.get_one(conn, task.id, user.user_id).id == task.id
    assert [t.id for t in task_service.get_all(conn, user.user_id)] == [task.id]
    assert [t.id for t in task_service.get_next_week(conn, user.user_id)] == [task.id]
