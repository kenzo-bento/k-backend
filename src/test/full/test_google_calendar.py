"""The Google Calendar integration over HTTP: connect, sync, webhook, push,
disconnect and reconnect. Google itself is a FakeCalendar."""

from urllib.parse import parse_qs, urlparse

import google_auth_oauthlib.flow as oauth_flow
import pytest

import data.watch_channels as watch_channels


@pytest.fixture
def oauth(monkeypatch):
    """Stub Google's code exchange."""

    def fetch_token(self, **kwargs):
        self.oauth2session.token = {"access_token": "access", "refresh_token": "refresh",
                                    "token_type": "Bearer", "expires_at": 9_999_999_999}

    monkeypatch.setattr(oauth_flow.Flow, "fetch_token", fetch_token)


def connect(client, headers):
    """Run /connect then Google's redirect to /callback, as a browser would."""
    response = client.get("/google/connect", headers=headers)
    assert response.status_code == 200
    state = parse_qs(urlparse(response.json()["authorization_url"]).query)["state"][0]
    # TestClient keeps the HttpOnly binding cookie set by /connect.
    callback = client.get("/google/callback", params={"code": "auth-code", "state": state})
    assert "google_connected=true" in callback.headers["location"], callback.headers["location"]
    return callback


def names(client, headers):
    return sorted(t["name"] for t in client.get("/task", headers=headers).json())


def notify(client, conn, user_id, state="exists"):
    channel = watch_channels.get_by_user_id(conn, user_id)
    return client.post("/google/webhook", headers={
        "X-Goog-Channel-ID": channel["channel_id"],
        "X-Goog-Resource-ID": channel["resource_id"],
        "X-Goog-Channel-Token": channel["channel_token"],
        "X-Goog-Resource-State": state,
    })


def test_full_lifecycle(client, register, oauth, fake_google, make_event, conn, now):
    user, headers = register()
    assert client.get("/google/status", headers=headers).json() == {"connected": False}

    # Connect: the first sync runs in the background and imports events.
    fake_google.changes = [make_event("evt-dentist", hours=5, summary="Dentist")]
    connect(client, headers)
    assert client.get("/google/status", headers=headers).json() == {"connected": True}
    assert names(client, headers) == ["Dentist"]
    assert watch_channels.get_by_user_id(conn, user["user_id"]) is not None

    # A change in Google arrives through the webhook.
    fake_google.changes = [make_event("evt-standup", hours=9, summary="Standup")]
    assert notify(client, conn, user["user_id"]).status_code == 204
    assert names(client, headers) == ["Dentist", "Standup"]

    # A manual edit in K. is pushed to Google.
    standup = next(t for t in client.get("/task", headers=headers).json() if t["name"] == "Standup")
    fake_google.store["evt-standup"] = {"id": "evt-standup"}
    client.patch(f"/task/{standup['id']}", json={"name": "Standup (moved)", "fixed": True}, headers=headers)
    assert fake_google.called("patch")[-1][1] == "evt-standup"

    # A manual delete in K. deletes the Google event, and the event is not
    # imported again when Google reports it.
    client.delete(f"/task/{standup['id']}", headers=headers)
    assert ("delete", "evt-standup") in fake_google.calls
    fake_google.changes = [make_event("evt-standup", hours=9, summary="Standup")]
    notify(client, conn, user["user_id"])
    assert names(client, headers) == ["Dentist"]

    # Disconnect removes the connection but keeps the tasks.
    assert client.delete("/google/disconnect", headers=headers).status_code == 200
    assert client.get("/google/status", headers=headers).json() == {"connected": False}
    assert fake_google.revoked == ["refresh"]
    assert names(client, headers) == ["Dentist"]
    assert conn.execute("select count(*) from map").fetchone()[0] == 0

    # Reconnecting relinks instead of duplicating, and imports what is new.
    fake_google.changes = [make_event("evt-dentist", hours=5, summary="Dentist"),
                           make_event("evt-lunch", hours=12, summary="Lunch")]
    connect(client, headers)
    assert names(client, headers) == ["Dentist", "Lunch"]


def test_events_endpoint(client, register, oauth, fake_google):
    _, headers = register()
    assert client.get("/google/events", headers=headers).status_code == 409

    connect(client, headers)
    fake_google.changes = [{"id": "evt-1"}]
    assert client.get("/google/events", headers=headers).json() == [{"id": "evt-1"}]


def test_webhook_for_another_users_channel_token_is_ignored(client, register, oauth, fake_google, conn):
    alice, alice_headers = register("alice")
    connect(client, alice_headers)
    channel = watch_channels.get_by_user_id(conn, alice["user_id"])
    fake_google.changes = []
    fake_google.calls.clear()

    response = client.post("/google/webhook", headers={
        "X-Goog-Channel-ID": channel["channel_id"],
        "X-Goog-Resource-ID": channel["resource_id"],
        "X-Goog-Channel-Token": "forged",
        "X-Goog-Resource-State": "exists",
    })

    assert response.status_code == 204
    assert fake_google.called("list") == []


def test_declined_consent_redirects_back(client, register):
    _, headers = register()
    response = client.get("/google/callback", params={"error": "access_denied"})
    assert "google_connected=false" in response.headers["location"]
    assert client.get("/google/status", headers=headers).json() == {"connected": False}


def test_callback_from_another_browser_is_rejected(client, register, oauth, fake_google):
    # The attacker's link is opened in a browser without the attacker's
    # binding cookie.
    _, attacker = register("attacker")
    url = client.get("/google/connect", headers=attacker).json()["authorization_url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    client.cookies.clear()

    response = client.get("/google/callback", params={"code": "c", "state": state})

    assert "reason=oauth_failed" in response.headers["location"]
    assert client.get("/google/status", headers=attacker).json() == {"connected": False}
