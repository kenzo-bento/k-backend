"""All-day tasks in the service layer, and their reminders."""

import uuid
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import data.notifications as queue
import service.all_day as service
import service.notifications as notifications
from error import Missing
from model.all_day import AllDayTaskCreate, AllDayTaskUpdate

UTC = timezone.utc


@pytest.fixture
def device(conn):
    def add(user_id: int):
        with conn:
            return queue.upsert_device(conn, user_id, "ios", uuid.uuid4(), uuid.uuid4().hex * 2,
                                       apns_environment="production")
    return add


def pending(conn, user_id):
    with conn:
        return conn.execute(
            """SELECT reminder_key, scheduled_at, all_day_task_id, payload FROM notification_deliveries
               WHERE user_id = %s AND status = 'pending' ORDER BY scheduled_at""",
            (user_id,),
        ).fetchall()


def new(day, **fields):
    return AllDayTaskCreate(name=fields.pop("name", "Conference"), start_date=day, category="work", **fields)


def local_today(tz_name):
    return datetime.now(ZoneInfo(tz_name)).date()


def test_crud_round_trip(conn, user):
    created = service.create(conn, user.user_id, new(date(2027, 5, 3), end_date=date(2027, 5, 4)))
    assert service.get_range(conn, user.user_id, date(2027, 5, 4), date(2027, 5, 4)) == [created]

    done = service.complete(conn, created.id, user.user_id, True)
    assert done.completed
    assert not service.complete(conn, created.id, user.user_id, False).completed

    renamed = service.modify(conn, created.id, AllDayTaskUpdate(name="Summit"), user.user_id)
    assert renamed.name == "Summit"

    service.delete(conn, created.id, user.user_id)
    with pytest.raises(Missing):
        service.get_one(conn, created.id, user.user_id)


def test_reversed_range_is_refused(conn, user):
    with pytest.raises(ValueError):
        service.get_range(conn, user.user_id, date(2027, 5, 4), date(2027, 5, 3))


def test_reminder_on_the_first_day_at_its_time_in_the_users_zone(conn, make_user, device):
    alice = make_user("alice", tz="America/New_York")
    device(alice.user_id)
    day = local_today("America/New_York") + timedelta(days=3)

    created = service.create(conn, alice.user_id, new(day, end_date=day + timedelta(days=2),
                                                       reminder_time=time(8, 30)))

    [(key, at, task_id, payload)] = pending(conn, alice.user_id)
    assert (key, task_id) == (f"allday:{created.id}", created.id)
    assert at == datetime.combine(day, time(8, 30), tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
    assert payload["url"] == f"/calendar?all_day={created.id}"
    assert payload["title"] == "Today"
    assert "runs through" in payload["body"]


def test_completed_disabled_moved_and_deleted_items_update_the_queue(conn, user, device):
    device(user.user_id)
    day = local_today("UTC") + timedelta(days=2)
    created = service.create(conn, user.user_id, new(day))
    assert len(pending(conn, user.user_id)) == 1

    service.complete(conn, created.id, user.user_id, True)
    assert pending(conn, user.user_id) == []
    service.complete(conn, created.id, user.user_id, False)
    assert len(pending(conn, user.user_id)) == 1

    service.modify(conn, created.id, AllDayTaskUpdate(start_date=day + timedelta(days=1),
                                                      end_date=day + timedelta(days=1)), user.user_id)
    [(_, at, _, _)] = pending(conn, user.user_id)
    assert at.date() == day + timedelta(days=1)

    service.modify(conn, created.id, AllDayTaskUpdate(reminder_enabled=False), user.user_id)
    assert pending(conn, user.user_id) == []

    service.modify(conn, created.id, AllDayTaskUpdate(reminder_enabled=True), user.user_id)
    service.delete(conn, created.id, user.user_id)
    assert pending(conn, user.user_id) == []


def test_reminder_time_already_passed_is_not_queued(conn, user, device):
    device(user.user_id)
    yesterday = local_today("UTC") - timedelta(days=1)
    service.create(conn, user.user_id, new(yesterday, end_date=yesterday + timedelta(days=3)))
    assert pending(conn, user.user_id) == []


def test_recheck_follows_the_task(conn, user, device):
    device(user.user_id)
    day = local_today("UTC") + timedelta(days=2)
    created = service.create(conn, user.user_id, new(day))
    [delivery_id] = [r[0] for r in conn.execute(
        "select id from notification_deliveries where user_id = %s", (user.user_id,)).fetchall()]
    delivery = queue.get_delivery(conn, delivery_id)
    assert delivery.all_day_task_id == created.id

    at = delivery.scheduled_at
    assert notifications.recheck(conn, delivery, at) is not None
    service.complete(conn, created.id, user.user_id, True)
    assert notifications.recheck(conn, delivery, at) is None
