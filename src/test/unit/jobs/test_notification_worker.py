"""The notification worker: claiming, delivery, retries, recovery."""

import threading
import uuid
from datetime import timedelta

import pytest

import data
import data.notifications as queue
import jobs.notification_worker as worker
import service.notifications as notifications
import service.task as task_service
from model.task import TaskCreate, TaskUpdate
from service.push_providers import Outcome, SendResult


class FakeProvider:
    """Records sends; ``outcomes[device_id]`` is a list of results to give in turn."""

    def __init__(self):
        self.sent: list[tuple[int, object]] = []
        self.outcomes: dict[int, list[SendResult]] = {}
        self.lock = threading.Lock()

    def send(self, device, message):
        with self.lock:
            self.sent.append((device.id, message))
            script = self.outcomes.get(device.id)
            return script.pop(0) if script else SendResult(Outcome.ACCEPTED)


@pytest.fixture
def providers():
    fake = FakeProvider()
    return {"ios": fake, "web": fake}


@pytest.fixture
def phone(conn, user):
    with conn:
        return queue.upsert_device(conn, user.user_id, "ios", uuid.uuid4(), "ab" * 32, apns_environment="production")


@pytest.fixture
def browser(conn, user):
    with conn:
        return queue.upsert_device(conn, user.user_id, "web", uuid.uuid4(), "https://push.example/sub-1",
                                   p256dh="key", auth="secret")


@pytest.fixture
def reminder(conn, user, now, phone):
    """A task starting in two hours with a reminder 15 minutes before; returns (task, due time)."""
    def make(name="Linear Algebra study session", hours=2, minutes=15, length=1):
        start = now + timedelta(hours=hours)
        task = task_service.create(conn, user.user_id, TaskCreate(
            name=name, start_time=start, end_time=start + timedelta(hours=length), priority=3, fixed=False,
            category="work", reminder_minutes_before=minutes))
        return task, start - timedelta(minutes=minutes)
    return make


def statuses(conn):
    with conn:
        return [r[0] for r in conn.execute("SELECT status FROM notification_deliveries ORDER BY id").fetchall()]


def delivery_row(conn):
    with conn:
        return conn.execute(
            "SELECT status, attempt_count, delivered_device_ids, last_error, next_attempt_at, sent_at"
            " FROM notification_deliveries ORDER BY id LIMIT 1").fetchone()


# --- sending -------------------------------------------------------------------

def test_nothing_is_sent_before_it_is_due(conn, providers, reminder):
    _, due = reminder()
    assert worker.run_once(conn, providers, due - timedelta(seconds=1))["claimed"] == 0
    assert providers["ios"].sent == []


def test_a_due_reminder_goes_to_every_active_device(conn, providers, reminder, phone, browser):
    task, due = reminder()
    counts = worker.run_once(conn, providers, due)

    assert counts == {"recovered": 0, "claimed": 1, "sent": 1}
    assert sorted(device for device, _ in providers["ios"].sent) == sorted([phone.id, browser.id])
    message = providers["ios"].sent[0][1]
    assert (message.title, message.body) == ("Upcoming task", "Linear Algebra study session starts in 15 minutes.")
    assert message.data["task_id"] == task.id and message.data["url"] == f"/calendar?task={task.id}"
    assert message.expires_at == int((task.start_time + notifications.LATE_GRACE).timestamp())

    status, attempts, delivered, error, _, sent_at = delivery_row(conn)
    assert (status, attempts, sorted(delivered), error) == ("sent", 1, sorted([phone.id, browser.id]), None)
    assert sent_at is not None


def test_a_sent_reminder_is_not_sent_again(conn, providers, user, reminder):
    _, due = reminder()
    worker.run_once(conn, providers, due)
    notifications.reconcile_user(conn, user.user_id, due)      # a later sync doesn't requeue it
    worker.run_once(conn, providers, due + timedelta(minutes=1))
    assert len(providers["ios"].sent) == 1 and statuses(conn) == ["sent"]


def test_no_device_marks_it_failed(conn, providers, user, reminder, phone):
    _, due = reminder()
    with conn:
        conn.execute("UPDATE push_devices SET is_active = false")
    worker.run_once(conn, providers, due)
    assert statuses(conn) == ["failed"]
    assert delivery_row(conn)[3] == "No active device"


# --- rechecked right before sending ----------------------------------------------------

def test_a_task_moved_after_queueing_is_not_sent_at_the_old_time(conn, providers, user, reminder):
    task, due = reminder()
    # Move it without the post-commit sync, as if that sync had been lost.
    with conn:
        conn.execute("UPDATE task SET start_time = start_time + interval '3 hours', end_time = end_time + interval '3 hours'")
    worker.run_once(conn, providers, due)
    assert providers["ios"].sent == [] and statuses(conn) == ["cancelled"]


def test_a_completed_or_deleted_task_is_not_sent(conn, providers, user, reminder):
    task, due = reminder()
    with conn:
        conn.execute("UPDATE task SET completed = true WHERE id = %s", (task.id,))
    worker.run_once(conn, providers, due)
    assert statuses(conn) == ["cancelled"]

    other, due2 = reminder(name="Other", hours=3)
    with conn:
        conn.execute("DELETE FROM task WHERE id = %s", (other.id,))
    worker.run_once(conn, providers, due2)
    assert statuses(conn) == ["cancelled", "cancelled"] and providers["ios"].sent == []


def test_too_late_once_the_task_is_well_under_way(conn, providers, reminder):
    task, _ = reminder()
    worker.run_once(conn, providers, task.start_time + notifications.LATE_GRACE + timedelta(seconds=1))
    assert statuses(conn) == ["cancelled"] and providers["ios"].sent == []


def test_a_when_it_starts_reminder_is_sent_at_the_start(conn, providers, reminder):
    task, due = reminder(minutes=0)
    assert due == task.start_time
    worker.run_once(conn, providers, due)
    assert statuses(conn) == ["sent"]
    assert providers["ios"].sent[0][1].body == "Linear Algebra study session is starting now."



def test_the_current_name_is_used(conn, providers, user, reminder):
    task, due = reminder()
    with conn:
        conn.execute("UPDATE task SET name = 'Renamed' WHERE id = %s", (task.id,))
    worker.run_once(conn, providers, due)
    assert providers["ios"].sent[0][1].body == "Renamed starts in 15 minutes."


# --- failures -------------------------------------------------------------------------

def test_a_transient_failure_retries_with_backoff(conn, providers, reminder, phone):
    _, due = reminder()
    providers["ios"].outcomes[phone.id] = [SendResult(Outcome.TRANSIENT, "APNs 503")]
    worker.run_once(conn, providers, due)

    status, attempts, delivered, error, next_attempt, _ = delivery_row(conn)
    assert (status, attempts, delivered) == ("pending", 1, [])
    assert "APNs 503" in error and next_attempt == due + worker.backoff(1)

    assert worker.run_once(conn, providers, due + timedelta(seconds=10))["claimed"] == 0   # still backing off
    worker.run_once(conn, providers, due + worker.backoff(1))
    assert statuses(conn) == ["sent"] and len(providers["ios"].sent) == 2


def test_a_retry_only_goes_to_the_devices_that_failed(conn, providers, reminder, phone, browser):
    _, due = reminder()
    providers["ios"].outcomes[browser.id] = [SendResult(Outcome.TRANSIENT, "timeout")]
    worker.run_once(conn, providers, due)
    worker.run_once(conn, providers, due + worker.backoff(1))

    sends = [device for device, _ in providers["ios"].sent]
    assert sends.count(phone.id) == 1 and sends.count(browser.id) == 2
    assert statuses(conn) == ["sent"]


def test_attempts_are_bounded(conn, providers, reminder, phone):
    _, due = reminder(hours=24 * 3, minutes=1440)    # a day of retries before it starts
    providers["ios"].outcomes[phone.id] = [SendResult(Outcome.TRANSIENT, "503")] * 10
    at = due
    for _ in range(worker.MAX_ATTEMPTS + 2):
        worker.run_once(conn, providers, at)
        at += timedelta(hours=1)   # past any backoff
    assert statuses(conn) == ["failed"]
    assert delivery_row(conn)[1] == worker.MAX_ATTEMPTS


def test_no_retry_that_would_land_too_late(conn, providers, reminder, phone):
    task, due = reminder(minutes=0)
    providers["ios"].outcomes[phone.id] = [SendResult(Outcome.TRANSIENT, "503")]
    # A first attempt 4m40s after the start: the next would be after the grace.
    worker.run_once(conn, providers, task.start_time + timedelta(minutes=4, seconds=40))
    assert statuses(conn) == ["failed"]


def test_an_invalid_token_deactivates_the_device(conn, providers, user, reminder, phone, browser):
    _, due = reminder()
    providers["ios"].outcomes[phone.id] = [SendResult(Outcome.INVALID, "Unregistered")]
    worker.run_once(conn, providers, due)

    with conn:
        active = conn.execute("SELECT id, is_active, last_error FROM push_devices ORDER BY id").fetchall()
    assert active == [(phone.id, False, "Unregistered"), (browser.id, True, None)]
    assert statuses(conn) == ["sent"]   # the browser still got it

    reminder(name="Next", hours=4)
    worker.run_once(conn, providers, due + timedelta(hours=2))
    assert [d for d, _ in providers["ios"].sent][-1] == browser.id    # the phone isn't tried again


def test_apns_environment_switch_is_remembered(conn, providers, reminder, phone):
    _, due = reminder()
    providers["ios"].outcomes[phone.id] = [SendResult(Outcome.ACCEPTED, environment="development")]
    worker.run_once(conn, providers, due)
    with conn:
        assert conn.execute("SELECT apns_environment FROM push_devices WHERE id = %s", (phone.id,)).fetchone() == ("development",)


# --- concurrency and crashes --------------------------------------------------------------

def test_claimed_rows_are_skipped_by_another_worker(conn, reminder, now):
    _, due = reminder()
    other = data.get_db()
    try:
        with conn:
            mine = queue.claim_due(conn, due, 10)
            # Still inside this worker's transaction: the row is locked.
            theirs = None
            with other:
                theirs = queue.claim_due(other, due, 10)
        assert (len(mine), theirs) == (1, [])
        with other:
            assert queue.claim_due(other, due, 10) == []   # processing now, not pending
    finally:
        other.close()


def test_concurrent_workers_send_each_reminder_exactly_once(conn, providers, reminder):
    # Twelve tasks 10 minutes apart, with offsets that make them all due at once.
    due_times = {reminder(name=f"Task {i}", hours=2 + i / 6, length=1 / 12, minutes=15 + 10 * i)[1] for i in range(12)}
    assert len(due_times) == 1
    latest = due_times.pop()

    def run():
        connection = data.get_db()
        try:
            worker.run_once(connection, providers, latest, batch=3)
            worker.run_once(connection, providers, latest, batch=3)
        finally:
            connection.close()

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    sent_ids = [message.data["delivery_id"] for _, message in providers["ios"].sent]
    assert len(sent_ids) == 12 and len(set(sent_ids)) == 12
    assert statuses(conn) == ["sent"] * 12


def test_a_crashed_worker_s_rows_are_recovered(conn, providers, reminder):
    _, due = reminder()
    with conn:
        assert len(queue.claim_due(conn, due, 10)) == 1      # claimed, then the worker died
    assert worker.run_once(conn, providers, due + timedelta(minutes=1))["claimed"] == 0   # not stuck long enough
    counts = worker.run_once(conn, providers, due + worker.STUCK_AFTER + timedelta(seconds=1))
    assert counts["recovered"] == 1 and counts["sent"] == 1
    assert delivery_row(conn)[1] == 2       # the crashed attempt counted


def test_an_error_mid_delivery_leaves_the_row_for_recovery(conn, providers, reminder, phone):
    _, due = reminder()

    class Boom:
        def send(self, device, message):
            raise RuntimeError("provider crashed")

    counts = worker.run_once(conn, {"ios": Boom(), "web": Boom()}, due)
    assert counts["error"] == 1 and statuses(conn) == ["processing"]
    worker.run_once(conn, providers, due + worker.STUCK_AFTER + timedelta(seconds=1))
    assert statuses(conn) == ["sent"]


def test_backoff_is_bounded():
    assert [worker.backoff(n).total_seconds() for n in (1, 2, 3)] == [30, 60, 120]
    assert worker.backoff(20).total_seconds() == worker.BACKOFF_CAP


def test_the_sweep_queues_reminders_for_users_with_devices(conn, user, now, phone, make_user, make_task):
    other = make_user("nodevice")
    make_task(user.user_id, "Mine", hours=24)
    make_task(other.user_id, "Theirs", hours=24)
    assert worker.sweep(conn, now) == 1
    with conn:
        users = conn.execute("SELECT DISTINCT user_id FROM notification_deliveries").fetchall()
    assert users == [(user.user_id,)]
