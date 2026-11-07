"""All-day tasks and Google Calendar: pushing, syncing back, and changes of kind."""

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

import data.all_day as all_day_data
import data.all_day_google as links
import data.mapping as mapping
import data.task as task_data
import service.all_day as service
import service.all_day_google as all_day_google
import service.integration as google
import service.prompt as prompt_service
from error import Missing
from model.all_day import AllDayTaskCreate, AllDayTaskUpdate, InternalAllDayTaskDelete
from model.prompt import Prompt
from schemas.schedule import ScheduleProposal

UTC = timezone.utc
TODAY = datetime.now(UTC).date()


def gtime(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


@pytest.fixture
def connected(user, connect_google, fake_google):
    connect_google(user.user_id)
    return fake_google


def new(name="Boston", start=TODAY + timedelta(days=3), **fields):
    return AllDayTaskCreate(name=name, start_date=start, category="personal", **fields)


def sync(conn, user):
    return google.sync_google_changes(conn, user.user_id)


def all_day_event(event_id, start, end=None, summary=None, updated=None, status="confirmed", k_id=None):
    """A Google all-day event from ``start`` to ``end`` (inclusive)."""
    event = {
        "id": event_id, "status": status, "summary": summary or event_id,
        "updated": gtime(updated or datetime.now(UTC)),
        "start": {"date": start.isoformat()},
        "end": {"date": ((end or start) + timedelta(days=1)).isoformat()},
    }
    if k_id is not None:
        event["extendedProperties"] = {"private": {"k_all_day_id": str(k_id)}}
    return event


# --- K. -> Google -------------------------------------------------------------------

def test_create_pushes_an_all_day_event_with_an_exclusive_end(conn, user, connected):
    item = service.create(conn, user.user_id, new(end_date=TODAY + timedelta(days=5)))

    [(_, event_id, body)] = connected.called("insert")
    assert body["start"] == {"date": (TODAY + timedelta(days=3)).isoformat(), "dateTime": None}
    assert body["end"] == {"date": (TODAY + timedelta(days=6)).isoformat(), "dateTime": None}
    assert body["extendedProperties"]["private"] == {"k_all_day_id": str(item.id)}
    assert links.get_event_id(conn, user.user_id, item.id) == event_id


def test_modify_patches_and_delete_removes_the_event(conn, user, connected):
    item = service.create(conn, user.user_id, new())
    [(_, event_id, _)] = connected.called("insert")

    service.modify(conn, item.id, AllDayTaskUpdate(name="Boston trip"), user.user_id)
    [(_, patched_id, body)] = connected.called("patch")
    assert (patched_id, body["summary"]) == (event_id, "Boston trip")

    service.delete(conn, item.id, user.user_id)
    assert connected.called("delete") == [("delete", event_id)]
    with pytest.raises(Missing):
        links.get_event_id(conn, user.user_id, item.id)
    assert links.is_deleted_event(conn, user.user_id, event_id)


def test_an_event_deleted_in_google_is_recreated_on_the_next_push(conn, user, connected):
    item = service.create(conn, user.user_id, new())
    [(_, first_id, _)] = connected.called("insert")
    connected.store.pop(first_id)

    service.modify(conn, item.id, AllDayTaskUpdate(name="Again"), user.user_id)

    [_, (_, second_id, _)] = connected.called("insert")
    assert links.get_event_id(conn, user.user_id, item.id) == second_id


def test_nothing_is_pushed_without_a_connection(conn, user, fake_google):
    service.create(conn, user.user_id, new())
    assert fake_google.calls == []


def test_a_failed_push_keeps_the_k_change(conn, user, connected):
    connected.fail["insert"] = 500
    item = service.create(conn, user.user_id, new())
    assert all_day_data.get_one(conn, item.id, user.user_id) == item


def test_the_planner_pushes_what_it_creates_and_deletes(conn, user, connected, monkeypatch):
    doomed = service.create(conn, user.user_id, new("Errands"))
    [(_, doomed_event, _)] = connected.called("insert")

    async def proposal(**kwargs):
        return ScheduleProposal(all_day_creates=[new("Birthday", fixed=True)],
                                all_day_deletes=[InternalAllDayTaskDelete(all_day_task_id=doomed.id)])
    monkeypatch.setattr(prompt_service, "generate_schedule", proposal)

    result = asyncio.run(prompt_service.create(conn, Prompt(input="x"), user.user_id, "UTC"))

    [created] = result.all_day_created
    assert links.get_event_id(conn, user.user_id, created.id)
    assert ("delete", doomed_event) in connected.calls


def test_backfill_pushes_items_made_before_sync_existed(conn, user, connected):
    with conn:
        [old] = all_day_data.create(conn, [new("Old")], user.user_id)
        all_day_data.create(conn, [new("Over", TODAY - timedelta(days=10))], user.user_id)

    assert all_day_google.backfill() == {"pushed": 1}
    assert links.get_event_id(conn, user.user_id, old.id)
    assert all_day_google.backfill() == {"pushed": 0}


# --- Google -> K. ------------------------------------------------------------------

def test_a_new_all_day_event_is_imported(conn, user, connected):
    connected.changes = [all_day_event("evt-1", TODAY + timedelta(days=2), TODAY + timedelta(days=4),
                                       summary="Conference")]

    assert sync(conn, user) == {"imported": 1}
    [item] = all_day_data.get_all(conn, user.user_id)
    assert (item.name, item.start_date, item.end_date, item.fixed, item.source) == \
        ("Conference", TODAY + timedelta(days=2), TODAY + timedelta(days=4), True, "evt-1")
    assert links.get_task_id(conn, user.user_id, "evt-1") == item.id
    assert sync(conn, user) == {"unchanged": 1}


def test_an_all_day_event_already_over_is_not_imported(conn, user, connected):
    connected.changes = [all_day_event("old", TODAY - timedelta(days=5), TODAY - timedelta(days=2))]
    assert sync(conn, user) == {"ignored": 1}
    assert all_day_data.get_all(conn, user.user_id) == []


@pytest.fixture
def linked(conn, user, connected):
    """An imported all-day event, as of an hour ago."""
    an_hour_ago = datetime.now(UTC) - timedelta(hours=1)
    connected.changes = [all_day_event("evt-1", TODAY + timedelta(days=2), summary="Trip", updated=an_hour_ago)]
    sync(conn, user)
    return all_day_data.get_by_source(conn, user.user_id, "evt-1")


def test_google_newer_is_pulled(conn, user, connected, linked):
    later = datetime.now(UTC) + timedelta(minutes=5)
    connected.changes = [all_day_event("evt-1", TODAY + timedelta(days=4), TODAY + timedelta(days=6),
                                       summary="Longer trip", updated=later)]

    assert sync(conn, user) == {"pulled": 1}
    item = all_day_data.get_one(conn, linked.id, user.user_id)
    assert (item.name, item.start_date, item.end_date) == \
        ("Longer trip", TODAY + timedelta(days=4), TODAY + timedelta(days=6))


def test_k_newer_is_pushed(conn, user, connected, linked):
    with conn:
        all_day_data.modify(conn, linked.id, AllDayTaskUpdate(name="Edited in K"), user.user_id,
                            updated_at=datetime.now(UTC) + timedelta(minutes=10))
    connected.store["evt-1"] = all_day_event("evt-1", TODAY + timedelta(days=2), summary="Trip")
    connected.changes = [all_day_event("evt-1", TODAY + timedelta(days=2), summary="Trip",
                                       updated=datetime.now(UTC))]

    assert sync(conn, user) == {"pushed": 1}
    [(_, event_id, body)] = connected.called("patch")
    assert (event_id, body["summary"]) == ("evt-1", "Edited in K")


def test_deleted_in_google_is_archived(conn, user, connected, linked):
    connected.changes = [{"id": "evt-1", "status": "cancelled", "updated": gtime(datetime.now(UTC))}]

    assert sync(conn, user) == {"deleted": 1}
    assert all_day_data.get_all(conn, user.user_id) == []
    assert links.is_deleted_event(conn, user.user_id, "evt-1")


def test_deleted_in_k_but_still_in_google_is_deleted_there(conn, user, connected, linked):
    service.delete(conn, linked.id, user.user_id)
    connected.calls.clear()
    connected.changes = [all_day_event("evt-1", TODAY + timedelta(days=2))]

    assert sync(conn, user) == {"deleted_remote": 1}
    assert connected.called("delete") == [("delete", "evt-1")]
    assert all_day_data.get_all(conn, user.user_id) == []


def test_a_k_event_is_recognised_by_its_property_before_the_link_is_stored(conn, user, connected):
    with conn:
        [item] = all_day_data.create(conn, [new()], user.user_id, updated_at=datetime.now(UTC))
    connected.changes = [all_day_event("evt-k", item.start_date, summary=item.name, updated=item.updated_at,
                                       k_id=item.id)]

    assert sync(conn, user) == {"unchanged": 1}
    assert links.get_task_id(conn, user.user_id, "evt-k") == item.id


def test_an_event_that_got_a_time_becomes_a_timed_task(conn, user, connected, linked):
    start = datetime.combine(TODAY + timedelta(days=2), datetime.min.time(), tzinfo=UTC) + timedelta(hours=9)
    connected.changes = [{
        "id": "evt-1", "status": "confirmed", "summary": "Trip briefing",
        "updated": gtime(datetime.now(UTC) + timedelta(minutes=5)),
        "start": {"dateTime": gtime(start)}, "end": {"dateTime": gtime(start + timedelta(hours=1))},
    }]

    assert sync(conn, user) == {"converted": 1}
    assert all_day_data.get_all(conn, user.user_id) == []
    [task] = task_data.get_all(conn, user.user_id)
    assert (task.start_time, task.fixed, task.source) == (start, True, "evt-1")
    assert mapping.get_task_id(conn, user.user_id, "evt-1") == task.id
    assert not links.is_deleted_event(conn, user.user_id, "evt-1")


def test_disconnect_forgets_all_day_links_but_keeps_the_items(conn, user, connected, linked):
    google.disconnect(conn, user.user_id)
    with pytest.raises(Missing):
        links.get_task_id(conn, user.user_id, "evt-1")
    assert all_day_data.get_one(conn, linked.id, user.user_id).name == "Trip"


def test_after_a_reconnect_an_imported_item_is_relinked_not_duplicated(conn, user, connected, connect_google, linked):
    google.disconnect(conn, user.user_id)
    connect_google(user.user_id)
    connected.changes = [all_day_event("evt-1", TODAY + timedelta(days=2), summary="Trip",
                                       updated=linked.updated_at)]

    assert sync(conn, user) == {"unchanged": 1}
    assert [item.id for item in all_day_data.get_all(conn, user.user_id)] == [linked.id]
