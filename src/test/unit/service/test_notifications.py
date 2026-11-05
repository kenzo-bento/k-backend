"""Reminder preferences and scheduling: which reminders are queued, when,
and how every path that changes tasks keeps the queue right."""

import asyncio
import uuid
from datetime import date, datetime, time, timedelta, timezone

import psycopg
import pytest
from pydantic import ValidationError

import data.notifications as queue
import data.task as task_data
import service.integration as google
import service.notifications as notifications
import service.prompt as prompt_service
import service.recurring as recurring_service
import service.task as task_service
from model.prompt import Prompt
from model.task import (
    InternalRecurringTaskUpdate,
    InternalTaskUpdate,
    RecurringTaskCreate,
    RecurringTaskUpdate,
    TaskCreate,
    TaskUpdate,
)
from schemas.schedule import ScheduleProposal

UTC = timezone.utc


# --- helpers ---------------------------------------------------------------------

@pytest.fixture
def device(conn):
    """Give a user an active iOS device, so reminders are queued for them."""
    def add(user_id: int, platform: str = "ios") -> queue.Device:
        with conn:
            if platform == "ios":
                return queue.upsert_device(conn, user_id, "ios", uuid.uuid4(), uuid.uuid4().hex * 2,
                                           apns_environment="production")
            return queue.upsert_device(conn, user_id, "web", uuid.uuid4(),
                                       f"https://push.example/{uuid.uuid4()}", p256dh="p", auth="a")
    return add


def rows(conn, user_id, status=None):
    qry = """SELECT reminder_key, scheduled_at, status, payload, task_id, recurring_task_id, occurrence_date
             FROM notification_deliveries WHERE user_id = %s"""
    params = [user_id]
    if status:
        qry += " AND status = %s"
        params.append(status)
    with conn:
        return conn.execute(qry + " ORDER BY scheduled_at, reminder_key", params).fetchall()


def pending(conn, user_id):
    return [(r[0], r[1]) for r in rows(conn, user_id, "pending")]


def new_task(now, name="Study", hours=24, length=1, **fields):
    start = now + timedelta(hours=hours)
    return TaskCreate(name=name, start_time=start, end_time=start + timedelta(hours=length),
                      priority=3, fixed=False, category="work", **fields)


def create(conn, user, now, **kwargs) -> object:
    return task_service.create(conn, user.user_id, new_task(now, **kwargs))


# --- preferences -----------------------------------------------------------------

def test_new_tasks_remind_15_minutes_before_by_default(conn, user, now):
    task = create(conn, user, now)
    assert (task.reminder_enabled, task.reminder_minutes_before) == (True, 15)
    stored = task_data.get_one(conn, task.id, user.user_id)
    assert (stored.reminder_enabled, stored.reminder_minutes_before) == (True, 15)


def test_custom_and_disabled_preferences_persist(conn, user, now):
    hour = create(conn, user, now, name="Meeting", reminder_minutes_before=60)
    off = create(conn, user, now, name="Lunch", hours=30, reminder_enabled=False)
    assert task_data.get_one(conn, hour.id, user.user_id).reminder_minutes_before == 60
    assert task_data.get_one(conn, off.id, user.user_id).reminder_enabled is False

    task_service.modify(conn, hour.id, TaskUpdate(fixed=False, reminder_minutes_before=1440), user.user_id)
    assert task_data.get_one(conn, hour.id, user.user_id).reminder_minutes_before == 1440


@pytest.mark.parametrize("minutes", [-1, 10081])
def test_out_of_range_offsets_are_refused(now, minutes):
    with pytest.raises(ValidationError):
        new_task(now, reminder_minutes_before=minutes)
    with pytest.raises(ValidationError):
        TaskUpdate(fixed=False, reminder_minutes_before=minutes)


def test_the_database_refuses_out_of_range_offsets_too(conn, user, now):
    task = create(conn, user, now)
    with pytest.raises(psycopg.errors.CheckViolation):
        with conn:
            conn.execute("UPDATE task SET reminder_minutes_before = 20000 WHERE id = %s", (task.id,))


def test_presets_and_custom_offsets_are_accepted(now):
    for minutes in (0, 5, 15, 30, 60, 1440, 45, 10080):
        assert new_task(now, reminder_minutes_before=minutes).reminder_minutes_before == minutes


def test_existing_rows_get_the_defaults(conn, user, now):
    """The migration's defaults: a row inserted without the new columns."""
    start = now + timedelta(days=1)
    with conn:
        conn.execute(
            """INSERT INTO task (user_id, name, start_time, end_time, priority, category, updated_at)
               VALUES (%s, 'Old', %s, %s, 3, 'work', now())""",
            (user.user_id, start, start + timedelta(hours=1)),
        )
    [task] = task_data.get_all(conn, user.user_id)
    assert (task.reminder_enabled, task.reminder_minutes_before) == (True, 15)


# --- scheduling ------------------------------------------------------------------

def test_no_device_no_reminders(conn, user, now):
    create(conn, user, now)
    assert rows(conn, user.user_id) == []


def test_creating_a_task_queues_one_reminder_at_start_minus_offset(conn, user, now, device):
    device(user.user_id)
    task = create(conn, user, now, name="Linear Algebra study session")

    [(key, at, status, payload, task_id, _, _)] = rows(conn, user.user_id)
    assert (key, status, task_id) == (f"task:{task.id}", "pending", task.id)
    assert at == task.start_time - timedelta(minutes=15)
    assert payload["title"] == "Upcoming task"
    assert payload["body"] == "Linear Algebra study session starts in 15 minutes."
    assert payload["url"] == f"/calendar?task={task.id}"


def test_rescheduling_moves_the_reminder(conn, user, now, device):
    device(user.user_id)
    task = create(conn, user, now)
    later = task.start_time + timedelta(hours=3)
    task_service.modify(conn, task.id, TaskUpdate(fixed=False, start_time=later, end_time=later + timedelta(hours=1)), user.user_id)

    assert pending(conn, user.user_id) == [(f"task:{task.id}", later - timedelta(minutes=15))]
    assert [r[2] for r in rows(conn, user.user_id)] == ["cancelled", "pending"]


def test_changing_the_offset_requeues(conn, user, now, device):
    device(user.user_id)
    task = create(conn, user, now)
    task_service.modify(conn, task.id, TaskUpdate(fixed=False, reminder_minutes_before=60), user.user_id)
    assert pending(conn, user.user_id) == [(f"task:{task.id}", task.start_time - timedelta(minutes=60))]
    [row] = rows(conn, user.user_id, "pending")
    assert row[3]["body"] == "Study starts in 1 hour."


def test_disabling_cancels_and_reenabling_restores_the_same_row(conn, user, now, device):
    device(user.user_id)
    task = create(conn, user, now)
    task_service.modify(conn, task.id, TaskUpdate(fixed=False, reminder_enabled=False), user.user_id)
    assert pending(conn, user.user_id) == []

    task_service.modify(conn, task.id, TaskUpdate(fixed=False, reminder_enabled=True), user.user_id)
    assert pending(conn, user.user_id) == [(f"task:{task.id}", task.start_time - timedelta(minutes=15))]
    assert len(rows(conn, user.user_id)) == 1   # the same row came back, no duplicate


def test_completing_cancels(conn, user, now, device):
    device(user.user_id)
    task = create(conn, user, now)
    task_service.modify(conn, task.id, TaskUpdate(fixed=False, completed=True), user.user_id)
    assert pending(conn, user.user_id) == []


def test_deleting_cancels(conn, user, now, device):
    device(user.user_id)
    task = create(conn, user, now)
    task_service.delete(conn, task.id, user.user_id)
    assert pending(conn, user.user_id) == []
    assert [r[2] for r in rows(conn, user.user_id)] == ["cancelled"]


def test_a_reminder_already_in_the_past_is_never_queued(conn, user, now, device):
    device(user.user_id)
    create(conn, user, now, hours=10 / 60)                  # starts in 10 minutes; 15 before is past
    later = create(conn, user, now, name="Later", hours=2)  # 15 before is still ahead
    assert pending(conn, user.user_id) == [(f"task:{later.id}", later.start_time - timedelta(minutes=15))]


def test_beyond_the_horizon_waits_for_the_sweep(conn, user, now, device):
    device(user.user_id)
    task = create(conn, user, now, hours=24 * 20)
    assert pending(conn, user.user_id) == []
    notifications.reconcile_user(conn, user.user_id, now + timedelta(days=10))
    assert pending(conn, user.user_id) == [(f"task:{task.id}", task.start_time - timedelta(minutes=15))]


def test_reconciling_again_changes_nothing(conn, user, now, device):
    device(user.user_id)
    create(conn, user, now)
    first = rows(conn, user.user_id)
    for _ in range(3):
        notifications.reconcile_user(conn, user.user_id)
    assert rows(conn, user.user_id) == first


def test_a_sent_reminder_is_never_queued_again(conn, user, now, device):
    device(user.user_id)
    task = create(conn, user, now)
    with conn:
        conn.execute("UPDATE notification_deliveries SET status = 'sent'")
    notifications.reconcile_user(conn, user.user_id)
    assert [r[2] for r in rows(conn, user.user_id)] == ["sent"]


def test_removing_the_last_device_cancels_pending(conn, user, now, device):
    phone = device(user.user_id)
    create(conn, user, now)
    with conn:
        queue.delete_device(conn, user.user_id, phone.id)
    notifications.reconcile_user(conn, user.user_id)
    assert pending(conn, user.user_id) == []


def test_users_dont_see_each_others_reminders(conn, make_user, now, device):
    alice, bob = make_user("alice"), make_user("bob")
    device(alice.user_id)
    device(bob.user_id)
    create(conn, alice, now)
    notifications.reconcile_user(conn, bob.user_id)
    assert len(rows(conn, alice.user_id)) == 1 and rows(conn, bob.user_id) == []


def test_reminder_time_follows_the_instant_across_dst(conn, make_user, device):
    """A task at 09:00 New York on the day DST ends: 15 minutes before is
    08:45 local, computed on the instant (no wall-clock arithmetic)."""
    user = make_user("ny", tz="America/New_York")
    device(user.user_id)
    start = datetime(2026, 11, 1, 9, 0)        # naive: the user's wall clock (EST after the change)
    task = task_service.create(conn, user.user_id, TaskCreate(
        name="Run", start_time=start, end_time=start + timedelta(hours=1), priority=3, fixed=False,
        category="personal"), "America/New_York")
    assert task.start_time == datetime(2026, 11, 1, 14, 0, tzinfo=UTC)
    notifications.reconcile_user(conn, user.user_id, datetime(2026, 10, 30, tzinfo=UTC))
    assert pending(conn, user.user_id) == [(f"task:{task.id}", datetime(2026, 11, 1, 13, 45, tzinfo=UTC))]


# --- recurring occurrences --------------------------------------------------------

def _tomorrow() -> date:
    return datetime.now(UTC).date() + timedelta(days=1)


@pytest.fixture
def choir(conn, user):
    """A weekly series starting tomorrow at 19:00 UTC."""
    def make(**fields):
        values = dict(title="Choir", day_of_week=_tomorrow().weekday(), start_time=time(19), end_time=time(21),
                      fixed=False, start_date=_tomorrow(), category="personal", timezone="UTC")
        values.update(fields)
        with conn:
            [rule] = recurring_service.create(conn, user.user_id, [RecurringTaskCreate(**values)])
        notifications.reconcile_user(conn, user.user_id)
        return rule
    return make


def test_each_occurrence_gets_its_own_reminder(conn, user, device, choir):
    device(user.user_id)
    rule = choir()
    keys = [key for key, _ in pending(conn, user.user_id)]
    first, second = _tomorrow(), _tomorrow() + timedelta(days=7)
    assert keys == [f"occurrence:{rule.id}:{first}", f"occurrence:{rule.id}:{second}"]
    at = pending(conn, user.user_id)[0][1]
    assert at == datetime.combine(first, time(18, 45), tzinfo=UTC)


def test_an_occurrence_reminder_follows_the_series_preference(conn, user, device, choir):
    device(user.user_id)
    rule = choir(reminder_minutes_before=30)
    assert pending(conn, user.user_id)[0][1] == datetime.combine(_tomorrow(), time(18, 30), tzinfo=UTC)

    recurring_service.modify(conn, rule.id, RecurringTaskUpdate(reminder_enabled=False), user.user_id)
    assert pending(conn, user.user_id) == []


def test_completing_or_cancelling_one_occurrence_cancels_only_its_reminder(conn, user, device, choir):
    device(user.user_id)
    rule = choir()
    recurring_service.complete(conn, user.user_id, rule.id, _tomorrow())
    assert [key for key, _ in pending(conn, user.user_id)] == [f"occurrence:{rule.id}:{_tomorrow() + timedelta(days=7)}"]
    recurring_service.cancel(conn, user.user_id, rule.id, _tomorrow() + timedelta(days=7))
    assert pending(conn, user.user_id) == []


def test_moving_one_occurrence_moves_its_reminder(conn, user, device, choir):
    device(user.user_id)
    rule = choir()
    start = datetime.combine(_tomorrow(), time(20), tzinfo=UTC)
    recurring_service.move(conn, user.user_id, rule.id, _tomorrow(), start, start + timedelta(hours=1))
    assert pending(conn, user.user_id)[0] == (f"occurrence:{rule.id}:{_tomorrow()}", start - timedelta(minutes=15))


def test_deleting_the_series_cancels_its_reminders(conn, user, device, choir):
    device(user.user_id)
    rule = choir()
    recurring_service.delete(conn, rule.id, user.user_id)
    assert pending(conn, user.user_id) == []


def test_detaching_an_occurrence_keeps_its_preference(conn, user, device, choir):
    device(user.user_id)
    rule = choir(reminder_minutes_before=60)
    task = recurring_service.detach(conn, user.user_id, rule.id, _tomorrow())
    assert task.reminder_minutes_before == 60
    assert (f"task:{task.id}", task.start_time - timedelta(minutes=60)) in pending(conn, user.user_id)


# --- the planner's proposals -------------------------------------------------------

@pytest.fixture
def propose(monkeypatch):
    def set_proposal(proposal):
        async def fake_generate_schedule(**kwargs):
            return proposal
        monkeypatch.setattr(prompt_service, "generate_schedule", fake_generate_schedule)
    return set_proposal


def plan(conn, user, text):
    return asyncio.run(prompt_service.create(conn, Prompt(input=text), user.user_id, None))


def test_a_planned_task_gets_the_reminder_the_agent_set(conn, user, now, device, propose):
    device(user.user_id)
    propose(ScheduleProposal(tasks=[
        new_task(now, "Meeting", reminder_minutes_before=60),   # "remind me an hour before my meeting"
        new_task(now, "Gym", hours=30),                          # default
        new_task(now, "Lunch", hours=27, reminder_enabled=False),  # "don't notify me about lunch"
    ]))
    result = plan(conn, user, "plan it")
    by_name = {item.name: item for item in result.items}
    assert (by_name["Meeting"].reminder_minutes_before, by_name["Gym"].reminder_minutes_before) == (60, 15)
    assert by_name["Lunch"].reminder_enabled is False

    queued = {key: at for key, at in pending(conn, user.user_id)}
    assert queued == {
        f"task:{by_name['Meeting'].id}": by_name["Meeting"].start_time - timedelta(minutes=60),
        f"task:{by_name['Gym'].id}": by_name["Gym"].start_time - timedelta(minutes=15),
    }


def test_a_planner_update_can_change_only_the_reminder(conn, user, now, device, propose, make_task):
    device(user.user_id)
    task = make_task(user.user_id, "Meeting")
    propose(ScheduleProposal(updates=[InternalTaskUpdate(id=task.id, fixed=False, reminder_minutes_before=30)]))
    plan(conn, user, "remind me 30 minutes before my meeting")
    assert pending(conn, user.user_id) == [(f"task:{task.id}", task.start_time - timedelta(minutes=30))]


def test_a_planner_series_update_can_turn_reminders_off(conn, user, device, propose, choir):
    device(user.user_id)
    rule = choir()
    propose(ScheduleProposal(recurring_updates=[InternalRecurringTaskUpdate(id=rule.id, reminder_enabled=False)]))
    plan(conn, user, "stop reminding me about choir")
    assert pending(conn, user.user_id) == []


def test_agents_cannot_propose_an_out_of_range_offset(now):
    with pytest.raises(ValidationError):
        new_task(now, reminder_minutes_before=99999)


# --- Google Calendar sync ---------------------------------------------------------------

def test_imported_events_get_one_reminder_however_often_they_sync(
    conn, user, device, connect_google, fake_google, make_event
):
    device(user.user_id)
    connect_google(user.user_id)
    event = make_event("evt-1", hours=24, summary="Dentist")
    fake_google.changes = [event]
    google.sync_google_changes(conn, user.user_id)

    [task] = task_data.get_all(conn, user.user_id)
    assert pending(conn, user.user_id) == [(f"task:{task.id}", task.start_time - timedelta(minutes=15))]

    fake_google.changes = [event]          # the same event again, unchanged
    google.sync_google_changes(conn, user.user_id)
    assert len(rows(conn, user.user_id)) == 1


def test_an_event_moved_in_google_moves_its_reminder(
    conn, user, device, connect_google, fake_google, make_event, now
):
    device(user.user_id)
    connect_google(user.user_id)
    fake_google.changes = [make_event("evt-1", hours=24, summary="Dentist")]
    google.sync_google_changes(conn, user.user_id)
    fake_google.changes = [make_event("evt-1", hours=26, summary="Dentist", updated=now + timedelta(minutes=5))]
    google.sync_google_changes(conn, user.user_id)

    [task] = task_data.get_all(conn, user.user_id)
    assert task.start_time == now + timedelta(hours=26)
    assert pending(conn, user.user_id) == [(f"task:{task.id}", task.start_time - timedelta(minutes=15))]
