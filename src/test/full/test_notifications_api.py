"""Push devices and reminder preferences through the HTTP API."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

import jobs.notification_worker as worker
from service.push_providers import Outcome, SendResult

UTC = timezone.utc
APNS_TOKEN = "a1" * 32


def ios(installation=None, token=APNS_TOKEN, **extra):
    return {"platform": "ios", "installation_id": str(installation or uuid.uuid4()), "token": token, **extra}


def web(installation=None, endpoint="https://fcm.googleapis.com/fcm/send/abc", **extra):
    return {"platform": "web", "installation_id": str(installation or uuid.uuid4()),
            "subscription": {"endpoint": endpoint, "keys": {"p256dh": "BPub", "auth": "secret"}}, **extra}


def devices(conn):
    with conn:
        return conn.execute(
            "SELECT user_id, platform, installation_id::text, token, is_active FROM push_devices ORDER BY id"
        ).fetchall()


def start_in(hours: float) -> tuple[str, str]:
    start = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=hours)
    return start.isoformat(), (start + timedelta(hours=1)).isoformat()


def new_task(client, headers, name="Study", hours=24, **fields):
    start, end = start_in(hours)
    response = client.post("/task", headers=headers, json={
        "name": name, "start_time": start, "end_time": end, "priority": 3, "fixed": False, "category": "work",
        **fields})
    assert response.status_code == 201, response.text
    return response.json()


# --- registration ---------------------------------------------------------------------

def test_register_an_ios_device(client, register, conn):
    user, headers = register("alice")
    response = client.post("/notifications/devices/register", headers=headers, json=ios())
    assert response.status_code == 200
    assert response.json()["platform"] == "ios" and response.json()["is_active"] is True
    [(owner, platform, _, token, active)] = devices(conn)
    assert (owner, platform, token, active) == (user["user_id"], "ios", APNS_TOKEN, True)


def test_registration_needs_sign_in(client):
    assert client.post("/notifications/devices/register", json=ios()).status_code == 401


@pytest.mark.parametrize("body", [
    {"platform": "ios", "installation_id": str(uuid.uuid4())},                              # no token
    {"platform": "ios", "installation_id": str(uuid.uuid4()), "token": "not hex!" * 8},
    {"platform": "web", "installation_id": str(uuid.uuid4())},                              # no subscription
    web(endpoint="http://insecure.example/push"),                                           # not https
    {**web(), "token": APNS_TOKEN},                                                         # mixed
    {"platform": "android", "installation_id": str(uuid.uuid4()), "token": APNS_TOKEN},
])
def test_malformed_registrations_are_refused(client, register, body):
    _, headers = register("alice")
    assert client.post("/notifications/devices/register", headers=headers, json=body).status_code == 422


def test_a_rotated_token_replaces_the_installation_s_row(client, register, conn):
    _, headers = register("alice")
    installation = uuid.uuid4()
    first = client.post("/notifications/devices/register", headers=headers, json=ios(installation)).json()
    second = client.post("/notifications/devices/register", headers=headers,
                         json=ios(installation, token="b2" * 32)).json()
    assert first["id"] == second["id"]
    assert [row[3] for row in devices(conn)] == ["b2" * 32]


def test_the_same_token_is_never_registered_twice(client, register, conn):
    """A reinstall (new installation id) or a browser that lost its storage."""
    _, headers = register("alice")
    client.post("/notifications/devices/register", headers=headers, json=web())
    client.post("/notifications/devices/register", headers=headers, json=web())   # same endpoint, new installation
    assert len(devices(conn)) == 1


def test_one_user_can_have_native_and_web_devices(client, register, conn):
    _, headers = register("alice")
    client.post("/notifications/devices/register", headers=headers, json=ios())
    client.post("/notifications/devices/register", headers=headers, json=web())
    assert sorted(row[1] for row in devices(conn)) == ["ios", "web"]


def test_signing_in_as_someone_else_moves_the_device(client, register, conn):
    alice, alice_headers = register("alice")
    bob, bob_headers = register("bob")
    installation = uuid.uuid4()
    client.post("/notifications/devices/register", headers=alice_headers, json=ios(installation))
    # Same phone, same token, now signed in as bob.
    assert client.post("/notifications/devices/register", headers=bob_headers, json=ios(installation)).status_code == 200
    assert [row[0] for row in devices(conn)] == [bob["user_id"]]


def test_an_installation_cant_be_taken_over_without_its_token(client, register, conn):
    alice, alice_headers = register("alice")
    _, bob_headers = register("bob")
    installation = uuid.uuid4()
    client.post("/notifications/devices/register", headers=alice_headers, json=ios(installation))
    response = client.post("/notifications/devices/register", headers=bob_headers,
                           json=ios(installation, token="c3" * 32))
    assert response.status_code == 409
    assert [(row[0], row[3]) for row in devices(conn)] == [(alice["user_id"], APNS_TOKEN)]


def test_delete_your_own_device_only(client, register, conn):
    _, alice_headers = register("alice")
    _, bob_headers = register("bob")
    device = client.post("/notifications/devices/register", headers=alice_headers, json=ios()).json()

    assert client.delete(f"/notifications/devices/{device['id']}", headers=bob_headers).status_code == 404
    assert len(devices(conn)) == 1
    assert client.delete(f"/notifications/devices/{device['id']}", headers=alice_headers).status_code == 204
    assert devices(conn) == []


def test_sign_out_everywhere_stops_reminders_on_every_device(client, register, conn):
    _, headers = register("alice")
    client.post("/notifications/devices/register", headers=headers, json=ios())
    client.post("/notifications/devices/register", headers=headers, json=web())
    assert client.post("/user/auth/logout-all", headers={**headers, "X-K-Refresh": "1"}).status_code == 204
    assert [row[4] for row in devices(conn)] == [False, False]


def test_config_exposes_only_the_public_key(client, monkeypatch):
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "BPublicKey")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "secret-private-key")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:k@example.com")
    monkeypatch.setenv("APNS_PRIVATE_KEY", "-----BEGIN PRIVATE KEY-----secret")
    response = client.get("/notifications/config")
    assert response.json() == {"vapid_public_key": "BPublicKey", "web_push": True, "apns": False}
    assert "secret" not in response.text


# --- reminder preferences over the task API ------------------------------------------

def test_task_api_defaults_and_updates_reminders(client, register):
    _, headers = register("alice")
    task = new_task(client, headers)
    assert (task["reminder_enabled"], task["reminder_minutes_before"]) == (True, 15)

    patched = client.patch(f"/task/{task['id']}", headers=headers,
                           json={"fixed": False, "reminder_minutes_before": 60}).json()
    assert patched["reminder_minutes_before"] == 60
    fetched = client.get(f"/task/{task['id']}", headers=headers).json()
    assert (fetched["reminder_enabled"], fetched["reminder_minutes_before"]) == (True, 60)   # after a reload

    client.patch(f"/task/{task['id']}", headers=headers, json={"fixed": False, "reminder_enabled": False})
    assert client.get(f"/task/{task['id']}", headers=headers).json()["reminder_enabled"] is False


@pytest.mark.parametrize("minutes", [-5, 10081, "soon"])
def test_task_api_refuses_bad_offsets(client, register, minutes):
    _, headers = register("alice")
    start, end = start_in(24)
    response = client.post("/task", headers=headers, json={
        "name": "X", "start_time": start, "end_time": end, "priority": 3, "fixed": False,
        "category": "work", "reminder_minutes_before": minutes})
    assert response.status_code == 422


def test_calendar_items_carry_the_preference(client, register):
    _, headers = register("alice")
    new_task(client, headers, reminder_minutes_before=30)
    start = datetime.now(UTC)
    items = client.get("/calendar", headers=headers, params={
        "start": start.isoformat(), "end": (start + timedelta(days=3)).isoformat()}).json()
    assert [(i["reminder_enabled"], i["reminder_minutes_before"]) for i in items] == [(True, 30)]


# --- end to end ---------------------------------------------------------------------

def test_from_registration_to_delivery(client, register, conn):
    _, headers = register("alice")
    task = new_task(client, headers, name="Linear Algebra study session", hours=1)
    # Registering queues reminders for tasks that already exist.
    client.post("/notifications/devices/register", headers=headers, json=ios())
    client.post("/notifications/devices/register", headers=headers, json=web())

    sent = []

    class Recorder:
        def send(self, device, message):
            sent.append((device.platform, message.body, message.data["task_id"]))
            return SendResult(Outcome.ACCEPTED)

    due = datetime.fromisoformat(task["start_time"]) - timedelta(minutes=15)
    counts = worker.run_once(conn, {"ios": Recorder(), "web": Recorder()}, due)

    assert counts["sent"] == 1
    assert sorted(sent) == [
        ("ios", "Linear Algebra study session starts in 15 minutes.", task["id"]),
        ("web", "Linear Algebra study session starts in 15 minutes.", task["id"]),
    ]
