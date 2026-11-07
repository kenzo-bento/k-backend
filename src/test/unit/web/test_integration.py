"""HTTP behaviour of the /google router."""

from urllib.parse import parse_qs, urlparse

import pytest

import service.integration as google
import web.integration as web_integration
from error import Missing

HEADERS = {
    "X-Goog-Channel-ID": "ch-1",
    "X-Goog-Resource-ID": "res-1",
    "X-Goog-Channel-Token": "secret",
    "X-Goog-Resource-State": "exists",
}


@pytest.fixture
def client(client_for):
    return client_for(web_integration.router)


@pytest.fixture
def background(stub):
    """Capture the background sync instead of running it."""
    return stub(google, "run_incremental_sync")


def redirect_query(response) -> dict:
    assert response.status_code == 307
    location = urlparse(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == "http://localhost:5173/settings"
    return {k: v[0] for k, v in parse_qs(location.query).items()}


def test_connect_returns_url_and_sets_binding_cookie(client, stub):
    stub(google, "get_authorization_url", ("https://accounts.google.com/auth?x=1", "the-binding"))

    response = client.get("/google/connect")

    assert response.json() == {"authorization_url": "https://accounts.google.com/auth?x=1"}
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("google_oauth_binding=the-binding")
    assert "HttpOnly" in cookie
    assert "Path=/google" in cookie
    assert "samesite=lax" in cookie.lower()
    assert "Secure" not in cookie


def test_connect_over_https_sets_a_cross_site_cookie(client, stub, monkeypatch):
    # Deployed, the frontend's fetch is cross-site, so only SameSite=None
    # (which requires Secure) lets the browser keep the cookie.
    monkeypatch.setattr(google, "REDIRECT_URI", "https://api.k.test/google/callback")
    stub(google, "get_authorization_url", ("https://accounts.google.com/auth?x=1", "the-binding"))

    cookie = client.get("/google/connect").headers["set-cookie"]

    assert "samesite=none" in cookie.lower()
    assert "Secure" in cookie


def test_connect_requires_auth(client_for):
    assert client_for(web_integration.router, authed=False).get("/google/connect").status_code == 401


def test_callback_success_redirects_and_starts_the_first_sync(client, stub, background):
    calls = stub(google, "handle_oauth_callback", 1)
    client.cookies.set("google_oauth_binding", "the-binding", domain="localhost.local", path="/google")

    response = client.get("/google/callback", params={"code": "c", "state": "s"})

    assert redirect_query(response) == {"google_connected": "true"}
    assert calls[0][1] == {"conn": calls[0][1]["conn"], "code": "c", "state": "s", "binding": "the-binding"}
    assert background == [((1,), {})]
    assert 'google_oauth_binding=""' in response.headers["set-cookie"]


def test_callback_when_user_declines(client, stub, background):
    calls = stub(google, "handle_oauth_callback", 1)
    response = client.get("/google/callback", params={"error": "access_denied"})
    assert redirect_query(response) == {"google_connected": "false", "reason": "access_denied"}
    assert calls == [] and background == []


def test_callback_without_code(client, stub):
    stub(google, "handle_oauth_callback", 1)
    response = client.get("/google/callback")
    assert redirect_query(response) == {"google_connected": "false", "reason": "invalid_request"}


def test_callback_oauth_failure(client, stub, background):
    stub(google, "handle_oauth_callback", google.OAuthError("bad state"))
    response = client.get("/google/callback", params={"code": "c", "state": "s"})
    assert redirect_query(response) == {"google_connected": "false", "reason": "oauth_failed"}
    assert background == []


def test_status(client, stub):
    stub(google, "get_connection_status", {"connected": True})
    assert client.get("/google/status").json() == {"connected": True}


def test_events(client, stub):
    calls = stub(google, "fetch_google_events", [{"id": "evt-1"}])
    response = client.get("/google/events", params={"time_min": "2027-01-01T00:00:00Z"})
    assert response.json() == [{"id": "evt-1"}]
    assert calls[0][1]["time_min"].year == 2027
    assert calls[0][1]["time_max"] is None


def test_events_errors(client, stub):
    stub(google, "fetch_google_events", Missing(msg="Google Calendar is not connected"))
    assert client.get("/google/events").status_code == 409
    stub(google, "fetch_google_events", google.GoogleAPIError("Google down", 500))
    assert client.get("/google/events").status_code == 502


def test_sync_is_not_implemented(client):
    assert client.post("/google/sync").status_code == 501


def test_disconnect(client, stub):
    calls = stub(google, "disconnect")
    assert client.delete("/google/disconnect").json() == {"message": "Google Calendar disconnected"}
    assert calls[0][0][1] == 1


def test_webhook_change_queues_a_sync(client, stub, background):
    stub(google, "verify_watch_notification", 7)
    response = client.post("/google/webhook", headers=HEADERS)
    assert response.status_code == 204
    assert background == [((7,), {})]


def test_webhook_sync_message_does_nothing(client, stub, background):
    stub(google, "verify_watch_notification", 7)
    assert client.post("/google/webhook", headers={**HEADERS, "X-Goog-Resource-State": "sync"}).status_code == 204
    assert background == []


def test_webhook_from_unknown_channel_is_acknowledged_and_ignored(client, stub, background):
    calls = stub(google, "verify_watch_notification", None)
    response = client.post("/google/webhook", headers=HEADERS)
    assert response.status_code == 204
    assert background == []
    assert calls[0][1] == {"channel_id": "ch-1", "resource_id": "res-1", "channel_token": "secret"}


def test_webhook_needs_no_login(client_for, stub, background):
    stub(google, "verify_watch_notification", 7)
    assert client_for(web_integration.router, authed=False).post("/google/webhook", headers=HEADERS).status_code == 204


# --- connecting from the iPhone app ------------------------------------------------------

def test_connect_for_the_app_returns_the_binding_instead_of_a_cookie(client, stub):
    stub(google, "get_authorization_url", ("https://accounts.google.com/o/oauth2/auth?x=1", "the-binding"))
    response = client.get("/google/connect", params={"native": "true"})
    assert response.json() == {"authorization_url": "https://accounts.google.com/o/oauth2/auth?x=1",
                               "binding": "the-binding", "callback_scheme": "com.kenneth.k"}
    assert "set-cookie" not in response.headers


def test_callback_hands_an_app_flow_back_to_the_app(client, stub, background):
    stub(google, "is_native_state", True)
    calls = stub(google, "handle_oauth_callback", 1)

    response = client.get("/google/callback", params={"code": "c", "state": "s"})

    assert response.status_code == 307
    location = urlparse(response.headers["location"])
    assert (location.scheme, location.netloc) == ("com.kenneth.k", "google-callback")
    assert parse_qs(location.query) == {"code": ["c"], "state": ["s"]}
    assert calls == [] and background == []

    declined = client.get("/google/callback", params={"error": "access_denied", "state": "s"})
    assert parse_qs(urlparse(declined.headers["location"]).query) == {"error": ["access_denied"]}


def test_native_callback_finishes_for_the_signed_in_user(client, stub, background):
    calls = stub(google, "handle_oauth_callback", 1)
    response = client.post("/google/native-callback", json={"code": "c", "state": "s", "binding": "b"})
    assert response.status_code == 200 and response.json() == {"connected": True}
    assert calls[0][1]["expected_user_id"] == 1 and calls[0][1]["binding"] == "b"
    assert background == [((1,), {})]


def test_native_callback_failure_is_400(client, stub, background):
    stub(google, "handle_oauth_callback", google.OAuthError("another account"))
    response = client.post("/google/native-callback", json={"code": "c", "state": "s", "binding": "b"})
    assert response.status_code == 400 and background == []


def test_native_callback_requires_auth(client_for):
    assert client_for(web_integration.router, authed=False).post(
        "/google/native-callback", json={"code": "c", "state": "s", "binding": "b"}).status_code == 401
